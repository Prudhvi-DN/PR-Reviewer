"""Regression tests for the issues in docs/known-issues.md (one section per issue number)."""
import json
import threading
import urllib.error
import urllib.request

import httpx
import pytest
from typer.testing import CliRunner

from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.secrets import find_committed_secrets
from pr_reviewer.builder import build_graph, load_facts, overlay_facts, sql_sort_key
from pr_reviewer.config import Settings
from pr_reviewer.indexers.base import is_test_path, wants_file
from pr_reviewer.indexers.sql import build_schema, parse_sql_file
from pr_reviewer.platforms import is_binary_path, parse_pr_url
from pr_reviewer.platforms.azure_devops import AzureDevOpsPlatform, work_item_ids
from pr_reviewer.report import SUMMARY_MARKER, build_document, finding_marker, pr_status

DTO = "src/Shop.Api/Models/OrderDto.cs"
SVC = "src/Shop.Api/Services/OrderService.cs"


def _seed(ws, role, path):
    return (ws.root / "seed" / role / path).read_text()


def _titles(result):
    return [f.title for f in result.findings]


# ── 1. secret detection ──────────────────────────────────────────────────────

def _secret_hits(path, text):
    cs = ChangeSet("webapi", [FileChange(path, "added", None, None, text + "\n")])
    return [e.name for f in find_committed_secrets(cs) for e in f.evidence]


@pytest.mark.parametrize("line", [
    "var token = tokenService.CreateToken(user);",
    "this.token = response.accessToken;",
    "const password = this.form.value.password;",
    "var resetToken = Guid.NewGuid().ToString();",
    "  basSasUrl: environment.basSasUrl,",
    'var tokenType = "Bearer";',
    'const TOKEN_KEY = "auth_token";',
    'private const string DefaultTokenRoute = "/connect/token";',
    "userDto.Password = Utility.ResolveClientPassword(userDto.Password, userDto.IsPlainPassword);",
])
def test_1_code_is_not_reported_as_a_secret(line):
    assert _secret_hits("src/Auth/Login.cs", line) == []


@pytest.mark.parametrize("path,line", [
    ("src/Auth/Login.cs", 'var apiKey = "q8Zk2LmP9xR4tV7wN3";'),
    ("src/Auth/Login.cs", 'var password = "Welcome1";'),
    ("src/Auth/Db.cs", 'var cs = "Server=sql;User Id=a;Password=S3cr3t!Pass;";'),
    ("src/Auth/Login.cs", 'var key = "AIzaSy' + "A" * 33 + '";'),
    (".env", "API_TOKEN=q8Zk2LmP9xR4tV7wN3"),
    ("appsettings.json", '"ClientSecret": "q8Zk2LmP9xR4tV7wN3"'),
    ("appsettings.json", '"Password": "some-plain-words"'),     # config stays strict, word-like or not
])
def test_1_real_secrets_are_still_reported(path, line):
    assert _secret_hits(path, line)


def test_1_ordinary_token_code_no_longer_fails_the_pr(ws):
    ws.change("webapi", {"src/Shop.Api/Services/TokenHelper.cs":
                         "namespace Shop.Api.Services;\npublic class TokenHelper {\n"
                         "  public string Make(ITokenService tokenService) {\n"
                         "    var token = tokenService.CreateToken();\n    return token;\n  }\n}\n"})
    result = ws.review("webapi")
    assert not any(f.rule == "committed-secret" for f in result.findings)
    assert pr_status(build_document(result), "critical")[0] != "failed"


# ── 2 / 3. definitions the PR never had are not "removed" by it ──────────────

def _add_note(ws):
    """OrderDto.Note, set in OrderService.ToDto."""
    return {DTO: _seed(ws, "webapi", DTO).replace(
                "    public decimal Total { get; set; }\n    public string CustomerName",
                "    public decimal Total { get; set; }\n    public string Note { get; set; } = \"\";\n    public string CustomerName"),
            SVC: _seed(ws, "webapi", SVC).replace("        Total = o.Total,", "        Total = o.Total,\n        Note = \"\",")}


def test_2_sibling_pr_editing_the_same_file(ws):
    ws.change("webapi", _add_note(ws), branch="sibling")
    sibling = ws.related("webapi", 201, branch="sibling")
    ws.change("webapi", {DTO: _seed(ws, "webapi", DTO).replace(
        "    public int Id { get; set; }", "    public int Id { get; set; }\n    public int Priority { get; set; }", 1)})
    result = ws.review("webapi", related=[sibling])
    assert not any("Note" in t for t in _titles(result)), _titles(result)


def test_3_conflict_with_develop(ws):
    ws.change("webapi", {DTO: _seed(ws, "webapi", DTO).replace('public string Status { get; set; } = "";',
                                                               'public string Status { get; set; } = "New";')})
    dev = _add_note(ws)
    dev[DTO] = dev[DTO].replace('public string Status { get; set; } = "";', 'public string Status { get; set; } = "Draft";')
    ws.merge_to_develop_remotely("webapi", dev)
    result = ws.review("webapi")
    assert not any("Note" in t for t in _titles(result)), _titles(result)
    assert any("merge conflicts" in n and DTO in n for n in result.notes), result.notes


def test_3_a_real_removal_is_still_reported_when_develop_moved(ws):
    ws.change("webapi", {DTO: _seed(ws, "webapi", DTO).replace(
        '    public string Status { get; set; } = "";\n    public decimal Total', '    public decimal Total')})
    ws.merge_to_develop_remotely("webapi", {DTO: _seed(ws, "webapi", DTO).replace(
        "namespace Shop.Api.Models;\n", "namespace Shop.Api.Models;\n// moved on\n")})
    result = ws.review("webapi")
    assert any(f.rule == "broken-reference" and "OrderDto.Status" in f.title for f in result.findings)


# ── 4. line numbers are those of the PR head file ────────────────────────────

def test_4_merged_to_head_line_map():
    head = "a\nb\nTARGET\nc\n"
    merged = "x1\nx2\na\nb\nTARGET\nc\n"     # develop added two lines on top
    fc = FileChange("f.cs", "modified", None, "a\nb\nOLD\nc\n", head, merged)
    assert fc.head_line(5) == 3 and fc.head_line(1) == 1
    assert FileChange("f.cs", "modified", None, "a", "b").head_line(7) == 7   # no merge: unchanged


def test_4_finding_uses_the_pr_head_line(ws):
    ws.change("webapi", {DTO: _seed(ws, "webapi", DTO).replace('public string Status { get; set; } = "";',
                                                               'public string OrderStatus { get; set; } = "";')})
    ws.merge_to_develop_remotely("webapi", {DTO: _seed(ws, "webapi", DTO).replace(
        "namespace Shop.Api.Models;\n", "namespace Shop.Api.Models;\n// a\n// b\n// c\n// d\n// e\n")})
    result = ws.review("webapi")
    f = next(f for f in result.findings if f.rule == "broken-reference" and "Status" in f.title)
    head = ws.changeset("webapi").file(DTO).head_content.splitlines()
    assert f.line == next(i + 1 for i, line in enumerate(head) if "OrderStatus" in line)


# ── Azure DevOps mock (5, 6, 10) ─────────────────────────────────────────────

OLD = "class A {\n  int X;\n}\n"
NEW = "class A {\n  int Y;\n}\n"


def _azure(threads=(), pages=None, calls=None):
    calls = [] if calls is None else calls

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else None
        calls.append((req.method, req.url.path, dict(req.url.params), body))
        p = req.url.path
        if p.endswith("/pullRequests/3"):
            return httpx.Response(200, json={"title": "T", "sourceRefName": "refs/heads/feat", "targetRefName": "refs/heads/develop",
                                             "lastMergeSourceCommit": {"commitId": "h1"}, "lastMergeTargetCommit": {"commitId": "mb"}})
        if p.endswith("/iterations"):
            return httpx.Response(200, json={"value": [{"id": 1, "commonRefCommit": {"commitId": "mb"}}]})
        if p.endswith("/iterations/1/changes"):
            skip = int(req.url.params.get("$skip", 0))
            return httpx.Response(200, json=(pages or [{"changeEntries": [
                {"changeType": "edit", "item": {"path": "/src/A.cs"}}]}])[skip // 2000 if pages else 0])
        if p.endswith("/items"):
            return httpx.Response(200, text=NEW if req.url.params["versionDescriptor.version"] == "h1" else OLD)
        if p.endswith("/threads") and req.method == "GET":
            return httpx.Response(200, json={"value": list(threads)})
        return httpx.Response(200, json={})

    az = AzureDevOpsPlatform(parse_pr_url("https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3"),
                             Settings(_env_file=None, AZURE_DEVOPS_TOKEN="pat"))
    az.http = httpx.Client(transport=httpx.MockTransport(handler), headers=az.http.headers)
    return az, calls


def _item(fp, line=2):
    return {"fingerprint": fp, "number": 1, "title": "X removed but still used", "severity": "critical",
            "category": "Breaking change", "source": "Knowledge graph",
            "location": {"repo": "webapi", "layer": "Web API", "file": "src/A.cs", "line": line, "url": None},
            "problem": "X was removed.", "impact": "Callers fail.", "affected": [], "resolution": "Callers use Y."}


def _thread(tid, fp, status):
    return {"id": tid, "status": status, "comments": [{"id": 1, "content": finding_marker(fp) + "\nold text"}]}


# ── 5. a review that could not run is visible ────────────────────────────────

def test_5_azure_post_error_sets_error_status_and_comment():
    az, calls = _azure()
    az.post_error("HTTP 401 Unauthorized")
    status = next(b for m, p, _, b in calls if m == "POST" and p.endswith("/statuses"))
    comment = next(b for m, p, _, b in calls if m == "POST" and p.endswith("/threads"))
    assert status["state"] == "error" and "401" in status["description"]
    assert SUMMARY_MARKER in comment["comments"][0]["content"] and "not completed" in comment["comments"][0]["content"]


def test_5_cli_reports_tool_errors_on_the_pr_and_in_the_pipeline(monkeypatch):
    from pr_reviewer import cli, platforms
    from pr_reviewer.config import get_settings

    class Broken:
        errors = []

        def target_branch(self):
            return "develop"

        def fetch_changeset(self, role):
            raise RuntimeError("HTTP 401 Unauthorized for url https://dev.azure.com/acme/...")

        def post_error(self, message):
            Broken.errors.append(message)

    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: Broken())
    monkeypatch.setattr(cli, "_sync", lambda s, offline, require=None: None)
    monkeypatch.setenv("TF_BUILD", "True")
    monkeypatch.delenv("PRR_STRICT", raising=False)
    get_settings.cache_clear()
    r = CliRunner().invoke(cli.app, ["review", "https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3",
                                     "--repo", "webapi", "--post", "--gate"])
    assert r.exit_code == 0                                   # still fail-open by default…
    assert "##vso[task.complete result=SucceededWithIssues;]" in r.output   # …but the build shows it
    assert "##vso[task.logissue type=warning]" in r.output
    assert Broken.errors and "401" in Broken.errors[0]       # and the PR gets an error status + comment


def test_5_strict_mode_still_fails(monkeypatch):
    from pr_reviewer import cli, platforms
    from pr_reviewer.config import get_settings

    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: (_ for _ in ()).throw(RuntimeError("no token")))
    monkeypatch.setenv("PRR_STRICT", "true")
    get_settings.cache_clear()
    r = CliRunner().invoke(cli.app, ["review", "https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3", "--repo", "webapi"])
    get_settings.cache_clear()
    assert r.exit_code == 1


# ── 6. inline threads follow the issues ──────────────────────────────────────

def test_6_threads_of_fixed_issues_are_closed_and_returning_ones_reopened():
    threads = [_thread(10, "aaa111", "active"),     # issue gone → fixed
               _thread(11, "bbb222", "fixed"),      # issue is back → active again
               _thread(12, "ccc333", "wontFix"),    # a person's decision → untouched
               _thread(13, "ddd444", "active")]     # still reported (below the inline threshold) → untouched
    az, calls = _azure(threads)
    cs = az.fetch_changeset("webapi")
    out = az.post(cs, SUMMARY_MARKER, [_item("bbb222")], ("succeeded", "ok"), current={"bbb222", "ddd444"})
    patches = {p.rsplit("/", 1)[-1]: b["status"] for m, p, _, b in calls if m == "PATCH" and "/threads/" in p and "comments" not in p}
    assert patches == {"10": "fixed", "11": "active"}
    assert out["resolved"] == 1 and out["reopened"] == 1 and out["inline"] == 0


def test_4_inline_comment_only_inside_the_diff():
    az, calls = _azure()
    cs = az.fetch_changeset("webapi")
    out = az.post(cs, SUMMARY_MARKER, [_item("abc1", line=2), _item("abc2", line=40)], None)
    assert out["inline"] == 1 and out["skipped_inline"] == 1


# ── 7a. deleting a table / proc file ─────────────────────────────────────────

def test_7a_deleted_table_file_is_one_finding(ws):
    ws.change("database", {"Tables/Orders.sql": None})
    result = ws.review("database")
    broken = [f for f in result.findings if f.rule == "broken-reference"]
    assert [f.title for f in broken] == ["Table `dbo.Orders` was removed but is still used"], _titles(result)
    assert broken[0].severity == "critical"
    names = {e.name for e in broken[0].evidence}
    assert "dbo.usp_GetOrderSummary" in names        # a proc reading its columns is listed under the table


def test_7a_deleted_proc_file(ws):
    ws.change("database", {"Procs/usp_GetOrderSummary.sql": None})
    result = ws.review("database")
    assert any(f.rule == "broken-reference" and "usp_GetOrderSummary" in f.title for f in result.findings), _titles(result)


def test_7a_moved_file_is_not_a_drop(ws):
    text = (ws.repo("database") / "Tables/Orders.sql").read_text()
    ws.change("database", {"Tables/Orders.sql": None, "Tables/Sales/Orders.sql": text})
    result = ws.review("database")
    assert not any(f.rule == "broken-reference" for f in result.findings), _titles(result)
    head = overlay_facts(build_graph(load_facts(ws.settings)), "database", ws.changeset("database").files)
    assert "db:table:dbo.orders" in head.graph.nodes


# ── 7b. SQL replay order ─────────────────────────────────────────────────────

ORDERS = "CREATE TABLE dbo.Orders (Id INT NOT NULL)\nGO\n"
ALTER = "ALTER TABLE dbo.Orders ADD Priority INT NULL\nGO\n"


def _replay(files, layout):
    ordered = sorted(files, key=lambda f: sql_sort_key(f[0], layout))
    return "priority" in build_schema([("database", p, parse_sql_file(t)) for p, t in ordered])["tables"]["dbo.orders"]["columns"]


def test_7b_sql_layouts():
    files = [("Migrations/V002__add_priority.sql", ALTER), ("Tables/Orders.sql", ORDERS)]
    assert not _replay(files, "path")          # previous behaviour (kept as the default)
    assert _replay(files, "migrations")        # versioned scripts run after the definitions
    # SSDT: the definition file is the truth, and a release script must not pre-empt it.
    assert not _replay([("ZRelease/1_17/add.sql", ALTER), ("Tables/Orders.sql", ORDERS)], "ssdt")
    assert sql_sort_key("__removed__", "ssdt") < sql_sort_key("Releases/a.sql", "ssdt") < sql_sort_key("dbo/Tables/a.sql", "ssdt")
    assert sql_sort_key("m/V2__a.sql", "migrations") < sql_sort_key("m/V10__a.sql", "migrations")


# ── 8. related PRs: work-item ids in branch names ────────────────────────────

def test_8_work_item_ids():
    assert work_item_ids("refs/heads/Feature/PBI-12345/add-x") == {"12345"}
    assert work_item_ids("feature/12345-add-x") == {"12345"}
    assert work_item_ids("users/jdoe/12345-add-x") == {"12345"}
    assert work_item_ids("bugfix/fix-login", "AB#12345 Fix login") == {"12345"}
    assert work_item_ids("bugfix/fix-login", "Fix login for 2024 users") == set()   # numbers in text are not ids
    assert work_item_ids("Cherry-Pick/PBI-777/x") == {"777"}


def test_8_note_when_waiting_and_no_related_prs_found(ws):
    from test_review_scenarios import _CALLER

    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    result = ws.review("webapi")
    assert any(f.pending for f in result.findings)
    assert any("No related pull requests were found" in n for n in result.notes)


# ── 9. local web UI refuses cross-site requests ──────────────────────────────

@pytest.fixture
def ui(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer

    from pr_reviewer.config import get_settings
    from pr_reviewer.ui.server import App, make_handler

    monkeypatch.setenv("PRR_GRAPH_PATH", str(tmp_path / "g.db"))
    get_settings.cache_clear()
    app = App()
    app._run = lambda job: None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    get_settings.cache_clear()


def _send(port, method="POST", headers=None, path="/api/reviews"):
    data = json.dumps({"mode": "pr", "pr_url": "https://dev.azure.com/o/p/_git/r/pullrequest/9"}).encode() if method == "POST" else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers or {})
    try:
        return urllib.request.urlopen(req).status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_9_ui_request_checks(ui):
    port = ui
    same = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"}
    assert _send(port, headers=same) == 201                                                    # the UI itself
    assert _send(port, headers={"Content-Type": "application/json"}) == 201                    # curl / CLI: no Origin
    assert _send(port, headers={"Content-Type": "text/plain"}) == 403                          # CSRF "simple request"
    assert _send(port, headers={**same, "Origin": "https://evil.example"}) == 403              # other site
    assert _send(port, headers={**same, "Origin": "http://127.0.0.1:9999"}) == 403            # other local port
    assert _send(port, headers={**same, "Host": f"evil.example:{port}"}) == 403                # DNS rebinding
    assert _send(port, "GET", headers={"Host": f"evil.example:{port}"}, path="/api/reviews") == 403
    assert _send(port, "GET", path="/api/reviews") == 200


# ── 10. smaller issues ───────────────────────────────────────────────────────

def test_10_test_file_detection():
    assert not is_test_path("src/Services/GetLatest.cs") and not is_test_path("src/Models/Contest.cs")
    assert is_test_path("tests/Shop.Api.Tests/OrderServiceTests.cs") and is_test_path("src/OrderTest.cs")
    assert is_test_path("src/app/order.service.spec.ts")


def test_10_packages_folder_only_skipped_for_the_api():
    assert wants_file("webapp", "packages/shared/src/order.model.ts")
    assert not wants_file("webapi", "packages/Newtonsoft.Json/lib/x.cs")


def test_10_azure_pages_through_changes_and_skips_binaries():
    page1 = {"changeEntries": [{"changeType": "edit", "item": {"path": f"/src/F{i}.cs"}} for i in range(2000)],
             "nextSkip": 2000, "nextTop": 2000}
    page2 = {"changeEntries": [{"changeType": "edit", "item": {"path": "/src/A.cs"}},
                               {"changeType": "add", "item": {"path": "/docs/logo.png"}},
                               {"changeType": "edit", "item": {"path": "/package-lock.json"}}], "nextSkip": 0, "nextTop": 0}
    az, calls = _azure(pages=[page1, page2])
    az.max_files = 5000
    cs = az.fetch_changeset("webapi")
    assert len(cs.files) == 2003
    fetched = {pr["path"] for m, p, pr, _ in calls if p.endswith("/items")}
    assert "/docs/logo.png" not in fetched and "/package-lock.json" not in fetched and "/src/A.cs" in fetched

    # above PRR_MAX_CHANGED_FILES (default 1500) nothing is downloaded: the PR is reported as too large instead
    az, calls = _azure(pages=[page1, page2])
    cs = az.fetch_changeset("webapi")
    assert cs.meta["too_large"] and len(cs.files) == 2003
    assert not any(p.endswith("/items") for m, p, pr, _ in calls)
    assert is_binary_path("a/b/IMAGE.PNG") and not is_binary_path("appsettings.json")


def test_10_defect_history_reads_the_baseline_ref():
    from pr_reviewer.analysis.impact import Impact
    from pr_reviewer.analysis.risk import score_risk
    from pr_reviewer.graph.model import KnowledgeGraph

    seen = []

    class Repo:
        def commit_subjects(self, path, days, ref="HEAD"):
            seen.append(ref)
            return ["fix crash"]

    cs = ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)])
    risk = score_risk(cs, [], Impact({}, []), {}, KnowledgeGraph(), Repo(), 180, "origin/develop")
    assert seen == ["origin/develop"] and any(f.name == "Defect history" for f in risk.factors)


class _Err(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status_code = status


def _fake_openai(monkeypatch, first_error):
    import openai

    calls = []

    class Completions:
        def create(self, **kw):
            calls.append(kw)
            if len(calls) == 1:
                raise first_error
            msg = type("M", (), {"content": json.dumps({"overview": "ok", "verdict": "looks safe"})})
            return type("R", (), {"choices": [type("C", (), {"message": msg})], "usage": None})

    class Client:
        def __init__(self, **kw):
            self.chat = type("Chat", (), {"completions": Completions()})

    monkeypatch.setattr(openai, "OpenAI", Client)
    return calls


def test_10_openai_retry_only_for_unsupported_parameters(monkeypatch):
    from pr_reviewer.analysis.impact import Impact
    from pr_reviewer.analysis.llm_review import run_llm_review

    s = Settings(_env_file=None, OPENAI_API_KEY="k", PRR_OPENAI_MODEL="m")
    cs = ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)])

    calls = _fake_openai(monkeypatch, _Err(400, "Unsupported value: 'temperature' does not support 0"))
    res = run_llm_review(s, cs, [], Impact({}, []), lambda r, p: None)
    assert len(calls) == 2 and "temperature" not in calls[1] and res.error is None

    calls = _fake_openai(monkeypatch, _Err(401, "Incorrect API key provided"))
    res = run_llm_review(s, cs, [], Impact({}, []), lambda r, p: None)
    assert len(calls) == 1 and "Incorrect API key" in res.error
