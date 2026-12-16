"""Regression tests for the platform / secrets / report fixes (one section per item)."""
import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.secrets import _line_hits, find_committed_secrets, redact
from pr_reviewer.config import Settings
from pr_reviewer.platforms import parse_pr_url
from pr_reviewer.platforms.azure_devops import AzureDevOpsPlatform
from pr_reviewer.platforms.github import GitHubPlatform
from pr_reviewer.report import SUMMARY_MARKER, finding_marker, gate, render_inline, render_markdown

OLD = "class A {\n  int X;\n}\n"
NEW = "class A {\n  int Y;\n}\n"


def _settings(**kw):
    return Settings(_env_file=None, **kw)


def _findings(path, text, allow=None):
    cs = ChangeSet("webapi", [FileChange(path, "added", None, None, text + "\n")])
    return find_committed_secrets(cs, allow=allow)


def _hits(path, text, allow=None):
    return [e.name for f in _findings(path, text, allow) for e in f.evidence]


# ── 1. quoted values with separators, XML config, C# verbatim / interpolated, TS backticks ──

REAL = [
    ("appsettings.json", '"ClientSecret": "abc,Def123xyz"', "abc,Def123xyz"),
    ("appsettings.json", '"Password": "correct horse battery"', "correct horse battery"),
    ("appsettings.json", '"SmtpPassword": "P@ss;w0rd!"', "P@ss;w0rd!"),
    ("appsettings.json", r'"ApiToken": "q8Zk\"2LmP9xR4tV7"', r'q8Zk\"2LmP9xR4tV7'),
    ("web.config", '<add key="ApiSecret" value="q8Zk2LmP9xR4tV7wN3"/>', "q8Zk2LmP9xR4tV7wN3"),
    ("App.config", '<add name="Db" connectionString="Server=x;User Id=a;Password=S3cr3t!Pass;"/>', "S3cr3t!Pass"),
    ("src/Auth/Login.cs", 'var password = @"Pa""ssw0rd1";', 'Pa""ssw0rd1'),   # review2 #2: a value with spaces in code is a sentence
    ("src/Auth/Login.cs", 'var apiKey = $"q8Zk2LmP9xR4tV7wN3{suffix}";', "q8Zk2LmP9xR4tV7wN3"),
    ("src/app/auth.ts", "const apiKey = `q8Zk2LmP9xR4tV7wN3`;", "q8Zk2LmP9xR4tV7wN3"),
]


@pytest.mark.parametrize("path,line,value", REAL)
def test_1_quoted_secrets_are_detected_and_redacted(path, line, value):
    assert _hits(path, line), line
    assert value not in redact(line)


@pytest.mark.parametrize("path,line", [
    ("src/Auth/Login.cs", 'var password = $"{prefix}{suffix}";'),        # purely expressions
    ("src/app/auth.ts", "const token = `${this.prefix}${this.value}`;"),
    ("src/Auth/Login.cs", 'logger.Log("Token: " + value);'),
])
def test_1_code_expressions_still_not_reported(path, line):
    assert _hits(path, line) == []


PROPERTY_LINES = [line for _, line, _ in REAL] + [
    '"Db": "Server=sql01;Database=App;User Id=app;Password=S3cr3t!Pass;"',
    "API_TOKEN=q8Zk2LmP9xR4tV7wN3",
    'var key = "AIzaSy' + "A" * 33 + '";',
    '"Password": "some-plain-words"',
    "<add key=\"SigningKey\" value='Zz9!aa77bbQQ'/>",
    'string s = @"Password=Abc123456;";',
]


@pytest.mark.parametrize("line", PROPERTY_LINES)
@pytest.mark.parametrize("path", ["appsettings.json", "src/A.cs", "web.config", ".env"])
def test_1_redact_masks_everything_detection_flags(line, path):
    for _kind, value in _line_hits(line, path):
        assert value and value not in redact(line), (path, line, value)


# ── 2. config false positives, medium for word-like values, allowlist ──

@pytest.mark.parametrize("line", [
    '"TokenEndpoint": "https://login.example.com/oauth2/token"',
    '"PasswordResetUrl": "https://app.example.com/reset-password"',
    '"KeyVaultSecretUri": "https://myvault.vault.azure.net/secrets/Db"',
    '"SecretName": "DbPasswordSecretName"',
    '"AccessTokenLifetime": "01:00:00"',
    '"TokenExpiryMinutes": "60"',
    '"ClientSecret": "@Microsoft.KeyVault(SecretUri=https://v.vault.azure.net/secrets/x)"',
    '"RefreshTokenEnabled": "true"',
    '"ApiKey": "https://example.com/docs/keys"',
    '"Token": 3600',
])
def test_2_config_names_and_benign_values_are_not_secrets(line):
    assert _hits("appsettings.json", line) == []


@pytest.mark.parametrize("line", [
    '"StorageSasUrl": "https://acct.blob.core.windows.net/c?sv=2020&sig=AbCdEf123456%3D"',
    '"FeedPasswordUrl": "https://user:Pa55word@feed.example.com/v3/index.json"',
])
def test_2_urls_with_credentials_are_still_secrets(line):
    assert _hits("appsettings.json", line)


def test_2_word_like_config_value_is_medium_random_is_critical():
    [f] = _findings("appsettings.json", '"Password": "some-words-here"')
    assert f.severity == "medium" and f.category == "security"
    [f] = _findings("appsettings.json", '"ClientSecret": "q8Zk2LmP9xR4tV7wN3"')
    assert f.severity == "critical"
    [f] = _findings("appsettings.json", '"Key": "AIzaSy' + "A" * 33 + '"')
    assert f.severity == "critical"


def test_2_allowlist_file_by_path_and_regex():
    line = '"ClientSecret": "q8Zk2LmP9xR4tV7wN3"'
    assert _hits("appsettings.json", line, allow="# comment\nsamples/**\n") != []
    assert _hits("samples/appsettings.json", line, allow="samples/*\n") == []
    assert _hits("appsettings.json", line, allow="re:^q8Zk2") == []
    assert _hits("appsettings.json", line, allow="re:ClientSecret") == []


def test_2_allowlist_added_by_the_pr_is_not_applied():
    # review2 #3: the allowlist comes from the target branch; a PR cannot silence its own findings.
    cs = ChangeSet("webapi", [FileChange("appsettings.json", "added", None, None, '"ClientSecret": "q8Zk2LmP9xR4tV7wN3"\n'),
                              FileChange(".prr-secrets-allow", "added", None, None, "appsettings.json\n")])
    assert len(find_committed_secrets(cs)) == 1


# ── 3. fail_on medium / low and validation ──

def _doc(items, regressions=(), awaiting=()):
    return {"issues": list(items), "regressions": list(regressions), "awaiting": list(awaiting), "verdict": "x",
            "risk": {"level": "low", "score": 1}}


def _it(sev, source="Knowledge graph"):
    return {"severity": sev, "source": source, "fingerprint": "f" + sev}


def test_3_gate_considers_regressions_at_or_above_fail_on():
    doc = _doc([], regressions=[_it("medium"), _it("high", "AI review")], awaiting=[_it("critical")])
    assert gate(doc, "medium") and gate(doc, "MEDIUM") and gate(doc, "low")
    assert not gate(doc, "high") and not gate(doc, "critical") and not gate(doc, "none")
    assert not gate(_doc([], regressions=[_it("critical", "AI review")]), "low")   # AI never gates
    assert not gate(_doc([], awaiting=[_it("critical")]), "low")                   # pending never gates


def test_3_settings_validate_severities():
    assert _settings(PRR_FAIL_ON="High").fail_on == "high"
    assert _settings(PRR_INLINE_MIN_SEVERITY="MEDIUM").inline_min_severity == "medium"
    with pytest.raises(Exception, match="PRR_FAIL_ON"):
        _settings(PRR_FAIL_ON="severe")
    with pytest.raises(Exception, match="PRR_INLINE_MIN_SEVERITY"):
        _settings(PRR_INLINE_MIN_SEVERITY="none!")


# ── 4. GitHub stale merge commit ──

def _gh(pulls, parents=("h1", "b2"), files=None, calls=None):
    calls = [] if calls is None else calls
    seq = list(pulls)

    def handler(req):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        p = req.url.path
        if p.endswith("/pulls/5"):
            return httpx.Response(200, json=seq.pop(0) if len(seq) > 1 else seq[0])
        if "/compare/" in p:
            return httpx.Response(200, json={"merge_base_commit": {"sha": "mb"}})
        if p.endswith("/pulls/5/files"):
            return httpx.Response(200, json=files or [{"filename": "src/A.cs", "status": "modified"}])
        if "/commits/" in p:
            return httpx.Response(200, json={"sha": "m1", "parents": [{"sha": s} for s in parents]})
        if "/contents/" in p:
            return httpx.Response(200, text=NEW if req.url.params["ref"] != "mb" else OLD)
        return httpx.Response(200, json=[])

    gh = GitHubPlatform(parse_pr_url("https://github.com/acme/shop-api/pull/5"), _settings(GITHUB_TOKEN="t"))
    gh.http = httpx.Client(transport=httpx.MockTransport(handler), headers=gh.http.headers)
    gh._sleep = lambda s: None
    return gh, calls


def _pull(mergeable):
    return {"title": "T", "head": {"sha": "h1", "ref": "feat"}, "base": {"sha": "b2", "ref": "develop"},
            "merge_commit_sha": "m1", "mergeable": mergeable}


def test_4_github_merge_commit_only_when_mergeable_true():
    gh, calls = _gh([_pull(None), _pull(None), _pull(True)])
    cs = gh.fetch_changeset("webapi")
    assert cs.meta["merged_with_target"] is True
    assert sum(1 for m, p, _ in calls if p.endswith("/pulls/5")) == 3


def test_4_github_mergeable_unknown_uses_head():
    gh, calls = _gh([_pull(None)])
    cs = gh.fetch_changeset("webapi")
    assert cs.meta["merged_with_target"] is False and cs.files[0].merged_content is None
    assert not any(pr.get("ref") == "m1" for _, p, pr in calls if "/contents/" in p)


def test_4_github_stale_merge_commit_not_used():
    gh, _ = _gh([_pull(True)], parents=("old-head", "b2"))
    assert gh.fetch_changeset("webapi").meta["merged_with_target"] is False


def test_4_github_poll_total_wait_is_bounded():
    gh, _ = _gh([_pull(None)])
    waited = []
    gh._sleep = waited.append
    gh.fetch_changeset("webapi")
    assert 0 < sum(waited) <= 10


# ── 5. CI env vars reach the container ──

ROOT = Path(__file__).resolve().parents[1]
CI_VARS = ["TF_BUILD", "GITHUB_ACTIONS", "SYSTEM_ACCESSTOKEN", "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI",
           "SYSTEM_TEAMPROJECT", "BUILD_BUILDID"]


@pytest.mark.parametrize("rel,needed", [
    ("pipelines/azure/pr-review-template.yml", ["TF_BUILD", "SYSTEM_ACCESSTOKEN", "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI",
                                                "SYSTEM_TEAMPROJECT", "BUILD_BUILDID", "PRR_STRICT"]),
    (".github/actions/pr-review/action.yml", ["GITHUB_ACTIONS", "GITHUB_TOKEN", "GITHUB_API_URL", "GITHUB_SERVER_URL",
                                              "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "PRR_STRICT"]),
])
def test_5_pipelines_pass_ci_env_into_docker(rel, needed):
    f = ROOT / rel
    if not f.exists():
        pytest.skip(f"{rel} not mounted")
    text = f.read_text()
    for var in needed:
        assert f"-e {var}" in text, var


def test_5_status_target_url_from_ci_env(monkeypatch):
    from pr_reviewer.platforms import ci_build_url

    monkeypatch.setenv("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", "https://dev.azure.com/acme/")
    monkeypatch.setenv("SYSTEM_TEAMPROJECT", "Shop")
    monkeypatch.setenv("BUILD_BUILDID", "42")
    assert ci_build_url() == "https://dev.azure.com/acme/Shop/_build/results?buildId=42"


# ── 6 / 7 / 9 / 13. Azure threads, statuses, AI threads ──

def _azure(threads=(), calls=None, head="h1"):
    calls = [] if calls is None else calls

    def handler(req):
        body = json.loads(req.content) if req.content else None
        calls.append((req.method, req.url.path, dict(req.url.params), body))
        p = req.url.path
        if p.endswith("/pullRequests/3"):
            return httpx.Response(200, json={"title": "T", "sourceRefName": "refs/heads/feat", "targetRefName": "refs/heads/develop",
                                             "lastMergeSourceCommit": {"commitId": head}, "lastMergeTargetCommit": {"commitId": "mb"}})
        if p.endswith("/iterations"):
            return httpx.Response(200, json={"value": [{"id": 1}, {"id": 4, "commonRefCommit": {"commitId": "mb"}}]})
        if p.endswith("/iterations/4/changes"):
            return httpx.Response(200, json={"changeEntries": [{"changeType": "edit", "item": {"path": "/src/A.cs"}}]})
        if p.endswith("/items"):
            return httpx.Response(200, text=NEW if req.url.params["versionDescriptor.version"] == "h1" else OLD)
        if p.endswith("/threads") and req.method == "GET":
            return httpx.Response(200, json={"value": list(threads)})
        return httpx.Response(200, json={})

    az = AzureDevOpsPlatform(parse_pr_url("https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3"),
                             _settings(AZURE_DEVOPS_TOKEN="pat"))
    az.http = httpx.Client(transport=httpx.MockTransport(handler), headers=az.http.headers)
    return az, calls


def _item(fp, line=2, source="Knowledge graph", rule="broken-reference", **kw):
    return {"fingerprint": fp, "number": 1, "title": "X removed but still used", "severity": "critical", "rule": rule,
            "category": "Breaking change", "source": source,
            "location": {"repo": "webapi", "layer": "Web API", "file": "src/A.cs", "line": line, "url": None},
            "problem": "X was removed.", "impact": "Callers fail.", "affected": [], "resolution": "Callers use Y.", **kw}


def test_6_summary_thread_created_closed_and_existing_active_one_closed():
    az, calls = _azure()
    cs = az.fetch_changeset("webapi")
    az.post(cs, SUMMARY_MARKER + "\nbody", [_item("aa11")], None)
    posts = [b for m, p, _, b in calls if m == "POST" and p.endswith("/threads")]
    assert posts[0]["status"] == "closed" and posts[1]["status"] == "active"   # summary / inline finding

    summary = {"id": 9, "status": "active", "comments": [{"id": 1, "content": SUMMARY_MARKER + "\nold"}]}
    az, calls = _azure([summary])
    az.post(cs, SUMMARY_MARKER + "\nnew", [], None)
    assert ("PATCH", "closed") in [(m, (b or {}).get("status")) for m, p, _, b in calls if p.endswith("/threads/9")]


def test_6_post_error_summary_is_closed():
    az, calls = _azure()
    az.post_error("boom")
    post = next(b for m, p, _, b in calls if m == "POST" and p.endswith("/threads"))
    assert post["status"] == "closed"


def _thread(tid, body, status="active"):
    return {"id": tid, "status": status, "comments": [{"id": 1, "content": body}]}


def test_7_ai_threads_not_closed_when_llm_did_not_run():
    ai_body = render_inline(_item("aa11", source="AI review", rule="ai-blocker"))
    graph_body = render_inline(_item("bb22"))
    az, calls = _azure([_thread(10, ai_body), _thread(11, graph_body)])
    cs = az.fetch_changeset("webapi")
    out = az.post(cs, SUMMARY_MARKER, [], None, current=set(), llm_ok=False)
    patched = {p.rsplit("/", 1)[-1] for m, p, _, b in calls if m == "PATCH" and (b or {}).get("status") == "fixed"}
    assert patched == {"11"} and out["resolved"] == 1

    az, calls = _azure([_thread(10, ai_body), _thread(11, graph_body)])
    az.post(cs, SUMMARY_MARKER, [], None, current=set(), llm_ok=True)
    patched = {p.rsplit("/", 1)[-1] for m, p, _, b in calls if m == "PATCH" and (b or {}).get("status") == "fixed"}
    assert patched == {"10", "11"}


def test_7_cli_passes_llm_flag(monkeypatch):
    from typer.testing import CliRunner

    from pr_reviewer import cli, platforms
    from pr_reviewer.analysis import engine
    from pr_reviewer.config import get_settings

    seen = {}

    class P:
        def target_branch(self):
            return "develop"

        def fetch_changeset(self, role):
            return ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)], head_sha="h1")

        def post(self, cs, summary, inline, status, current=None, llm_ok=True):
            seen["llm_ok"] = llm_ok
            return {"summary": "created", "inline": 0, "skipped_inline": 0}

    from pr_reviewer.analysis.impact import Impact
    from pr_reviewer.analysis.risk import Risk

    def fake_review(s, cs, use_llm=True, log=None, related=None):
        return engine.ReviewResult(cs, [], Risk(0, "low"), Impact({}, []), {}, "", [], {}, {"called": False}, "")

    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: P())
    monkeypatch.setattr(cli, "_sync", lambda s, offline, require=None: None)
    monkeypatch.setattr(engine, "review", fake_review)
    monkeypatch.setattr("pr_reviewer.related.resolve_related", lambda *a, **k: ([], []))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("PRR_OPENAI_MODEL", "test-model")
    get_settings.cache_clear()
    r = CliRunner().invoke(cli.app, ["review", "https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3",
                                     "--repo", "webapi", "--post"])
    get_settings.cache_clear()
    assert r.exit_code == 0, r.output
    assert seen["llm_ok"] is False


def test_9_status_carries_iteration_id():
    az, calls = _azure()
    cs = az.fetch_changeset("webapi")
    assert cs.meta["iteration"] == 4
    az.post(cs, SUMMARY_MARKER, [], ("succeeded", "ok"))
    status = next(b for m, p, _, b in calls if m == "POST" and p.endswith("/statuses"))
    assert status["iterationId"] == 4


def test_13_upsert_summary_ignores_finding_threads_quoting_the_marker():
    sneaky = _thread(5, finding_marker("abc123") + "\nAI text mentions <!-- prr:summary --> here")
    az, calls = _azure([sneaky])
    cs = az.fetch_changeset("webapi")
    out = az.post(cs, SUMMARY_MARKER + "\nnew", [], None)
    assert out["summary"] == "created"
    assert not any(m == "PATCH" and "/threads/5/comments" in p for m, p, _, _ in calls)


def test_13_ai_text_is_neutralised():
    evil = ("See <img src=x onerror=alert(1)> and ![pixel](https://evil.example/t.png) or [docs](https://evil.example/x) "
            "@alice <!-- prr:summary --> prr:finding:deadbeef")
    item = _item("cc33", source="AI review", rule="ai-blocker", problem=evil, title="Bad @bob <b>x</b>")
    out = render_inline(item)
    body = out.split("\n", 2)[-1]
    assert "<img" not in out and "<b>" not in out
    assert "![" not in out and "](https://evil.example" not in out
    assert "@alice" not in out and "@bob" not in out
    assert "prr:summary" not in out and "prr:finding:deadbeef" not in body
    assert out.startswith(finding_marker("cc33"))   # our own marker survives
    doc = {"verdict": "Review recommended", "verdict_reason": "", "summary": evil,
           "risk": {"score": 10, "level": "low", "factors": []},
           "scope": {"repo": "webapi", "layer": "Web API", "source_branch": "f", "target_branch": "develop", "files": [],
                     "lines": 0, "url": ""},
           "issues": [], "regressions": [item], "awaiting": [], "related": [], "dependencies": [],
           "observations": [{"title": "<script>x</script>", "problem": "@carol", "file": "", "line": 0}],
           "impact": [], "baseline": [], "notes": []}
    md = render_markdown(doc)
    assert md.count("prr:summary") == 1 and md.startswith(SUMMARY_MARKER)
    assert "<img" not in md and "<script>" not in md and "@alice" not in md and "@carol" not in md


# ── 8. LLM JSON shapes ──

@pytest.mark.parametrize("payload", [[1, 2], None, "text", {"security": "nope", "blockers": {"a": 1},
                                                           "regression_risks": [1, "x", None]}])
def test_8_llm_odd_json_does_not_crash(monkeypatch, payload):
    from pr_reviewer.analysis import llm_review
    from pr_reviewer.analysis.impact import Impact

    class FakeCompletions:
        def create(self, **kw):
            msg = type("M", (), {"content": json.dumps(payload)})
            return type("R", (), {"choices": [type("C", (), {"message": msg})], "usage": None})

    class FakeOpenAI:
        def __init__(self, **kw):
            self.chat = type("Ch", (), {"completions": FakeCompletions()})()

    import openai
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    cs = ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)])
    r = llm_review.run_llm_review(_settings(OPENAI_API_KEY="k", PRR_OPENAI_MODEL="m"), cs, [], Impact({}, []),
                                  lambda a, b: None)
    assert r.called
    if not isinstance(payload, dict):
        assert r.error and r.findings == []


def test_8_affected_string_is_one_item():
    from pr_reviewer.analysis.llm_review import normalize_report

    cs = ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)])
    rep = normalize_report({"regression_risks": [{"title": "T", "severity": 3, "line": "two", "file": ["x"],
                                                  "affected": "Web API: Foo"}, "junk"]}, cs)
    assert rep["regression_risks"][0]["affected"] == ["Web API: Foo"]
    assert rep["regression_risks"][0]["severity"] == "medium"


# ── 9. UI refuses to post an old review after new commits ──

def _app(monkeypatch, tmp_path):
    from pr_reviewer.config import get_settings
    from pr_reviewer.ui import server

    monkeypatch.setenv("PRR_GRAPH_PATH", str(tmp_path / "graph.db"))
    get_settings.cache_clear()
    app = server.App()
    get_settings.cache_clear()
    return server, app


def _job(server, platform):
    job = server.Job("j1", {"mode": "pr", "pr_url": "u"}, "t")
    job._platform = platform
    job._cs = ChangeSet("webapi", [], head_sha="h1", url="u")
    job._review = {"issues": [], "regressions": [], "awaiting": [], "verdict": "No blocking issues found",
                   "risk": {"level": "low", "score": 0}}
    return job


def test_9_ui_post_refuses_when_head_moved(monkeypatch, tmp_path):
    server, app = _app(monkeypatch, tmp_path)

    class P:
        def head_sha(self):
            return "h2"

        def post(self, *a, **k):
            raise AssertionError("must not post")

    app.jobs["j1"] = _job(server, P())
    with pytest.raises(server.Conflict):
        app.post("j1")


# ── 10. tokens only go to known hosts ──

@pytest.mark.parametrize("url", ["https://evil.example/acme/shop/pull/1", "https://evilgithub.com/a/b/pull/1",
                                 "https://github.com.evil.example/a/b/pull/1",
                                 "https://tfs.evil.example/Coll/Proj/_git/Repo/pullrequest/3"])
def test_10_unknown_hosts_are_refused(url):
    with pytest.raises(ValueError):
        parse_pr_url(url)


def test_10_known_and_configured_hosts():
    assert parse_pr_url("https://github.com/a/b/pull/1").api_url == "https://api.github.com"
    ghe = parse_pr_url("https://ghe.corp/a/b/pull/1", "https://ghe.corp/api/v3")
    assert ghe.platform == "github" and ghe.api_url == "https://ghe.corp/api/v3"
    assert parse_pr_url("https://git.corp/a/b/pull/1", github_hosts=["git.corp"]).platform == "github"
    tfs = parse_pr_url("https://tfs.corp/tfs/Coll/Proj/_git/Repo/pullrequest/3", azure_hosts=["tfs.corp"])
    assert tfs.platform == "azure" and tfs.org_url == "https://tfs.corp/tfs/Coll" and tfs.project == "Proj"
    assert parse_pr_url("https://acme.visualstudio.com/Shop/_git/Api/pullrequest/2").platform == "azure"


def test_10_hosts_from_env(monkeypatch):
    monkeypatch.setenv("PRR_GITHUB_HOSTS", "git.corp")
    assert parse_pr_url("https://git.corp/a/b/pull/1").platform == "github"


# ── 11. SQLite store ──

def test_11_store_wal_busy_timeout_and_atomic_index_run(tmp_path):
    # review2 #6: one transaction per index run (WAL keeps readers unblocked); readers never see a partial run.
    from pr_reviewer.graph import store as store_mod
    from pr_reviewer.graph.model import FileFacts

    assert int(store_mod.INDEX_VERSION) >= 6  # bumped whenever indexer output changes
    st = store_mod.FactStore(tmp_path / "g.db", batch_size=2)
    assert st.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert st.db.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000
    for i in range(3):
        st.put(f"s{i}", FileFacts(repo="webapi", path=f"f{i}.cs"))
    other = store_mod.FactStore(tmp_path / "g.db")
    assert len(other.shas("webapi")) == 0          # nothing visible before the run commits
    st.commit()
    assert len(other.shas("webapi")) == 3
    other.close()
    st.close()


# ── 12. UI job registry and post races ──

def test_12_concurrent_posts_are_serialised(monkeypatch, tmp_path):
    server, app = _app(monkeypatch, tmp_path)
    monkeypatch.setattr("pr_reviewer.report.render_markdown", lambda doc: "md")
    active, peak, posts = [0], [0], []

    class P:
        def head_sha(self):
            return "h1"

        def post(self, cs, summary, inline, status, current=None, llm_ok=True):
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            time.sleep(0.05)
            posts.append(1)
            active[0] -= 1
            return {"summary": "created"}

    app.jobs["j1"] = _job(server, P())
    ts = [threading.Thread(target=app.post, args=("j1",)) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert peak[0] == 1 and len(posts) == 4
    assert isinstance(app.job_list(), list)


# ── 14. GitHub skips binary files ──

def test_14_github_does_not_download_binaries():
    gh, calls = _gh([_pull(False)], files=[{"filename": "img/logo.png", "status": "modified"},
                                           {"filename": "package-lock.json", "status": "modified"},
                                           {"filename": "src/A.cs", "status": "modified"}])
    cs = gh.fetch_changeset("webapi")
    fetched = {p for _, p, _ in calls if "/contents/" in p}
    assert fetched == {"/repos/acme/shop-api/contents/src/A.cs"}
    assert [f.path for f in cs.files] == ["img/logo.png", "package-lock.json", "src/A.cs"]


# ── 15. patch without trailing newline ──

def test_15_patch_no_trailing_newline():
    f = FileChange("x.txt", "modified", None, "a\nb\nc", "a\nb\nX\nY")
    assert f.added_lines == {3, 4} and f.lines_changed == 3
    assert "\\ No newline at end of file" in f.patch
    assert "c+X" not in f.patch
    assert f.hunk_lines == {1, 2, 3, 4}


def test_15_removed_sql_comment_lines_are_counted():
    f = FileChange("a.sql", "modified", None, "-- note\nSELECT 1\n", "SELECT 1\n++x\n")
    assert f.lines_changed == 2 and f.added_lines == {2}


# ── 16. risk consistent with blocking findings ──

def test_16_blocking_finding_floors_risk_high():
    from pr_reviewer.analysis.impact import Impact
    from pr_reviewer.analysis.risk import score_risk
    from pr_reviewer.analysis.rules import Finding
    from pr_reviewer.graph.model import KnowledgeGraph

    cs = ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)])
    crit = Finding(rule="committed-secret", severity="critical", title="t", message="m", category="security")
    r = score_risk(cs, [crit], Impact({}, []), {}, KnowledgeGraph(), None)
    assert r.level in ("high", "critical") and r.score >= 60
    assert round(sum(f.points for f in r.factors)) >= r.score - 1
    med = Finding(rule="x", severity="medium", title="t", message="m", category="regression-risk")
    r = score_risk(cs, [med], Impact({}, []), {}, KnowledgeGraph(), None)
    assert r.level == "medium"
    ai = Finding(rule="ai-blocker", severity="critical", title="t", message="m", category="blocker", source="llm")
    r = score_risk(cs, [ai], Impact({}, []), {}, KnowledgeGraph(), None)
    assert r.score < 60                                # AI findings are advice: no floor


# ── 1b. secrets already on the target branch are not "committed by this PR" ──

SECRET_JSON_BASE = '﻿{\n  "Auth": {\n    "Issuer": "me",\n    "ClientSecret": "q8Zk2LmP9xR4tV7wN3"\n  }\n}'
SECRET_JSON_HEAD = ('﻿{\n  "Auth": {\n    "ClientSecret": "q8Zk2LmP9xR4tV7wN3",\n'
                    '    "ApiKey": "Zr7Yq2WvX9pL4mN8kT",\n    "Issuer": "me"\n  }\n}')


def test_1b_existing_secret_is_medium_and_new_one_critical():
    cs = ChangeSet("webapi", [FileChange("appsettings.json", "modified", None, SECRET_JSON_BASE, SECRET_JSON_HEAD)])
    by_rule = {f.rule: f for f in find_committed_secrets(cs)}
    assert by_rule["committed-secret"].severity == "critical"
    assert [e.line for e in by_rule["committed-secret"].evidence] == [4]          # only the new ApiKey
    old = by_rule["existing-secret"]
    assert old.severity == "medium" and old.category == "security" and "already" in old.title
    text = old.title + old.message + " ".join(e.name for e in old.evidence)
    assert "q8Zk2LmP9xR4tV7wN3" not in text and "Zr7Yq2WvX9pL4mN8kT" not in text


def test_1b_reordered_file_only_existing_secret_does_not_gate():
    head = SECRET_JSON_BASE.replace('"Issuer": "me",\n    "ClientSecret": "q8Zk2LmP9xR4tV7wN3"',
                                    '"ClientSecret": "q8Zk2LmP9xR4tV7wN3",\n    "Issuer": "me"')
    cs = ChangeSet("webapi", [FileChange("appsettings.json", "modified", None, SECRET_JSON_BASE, head)])
    [f] = find_committed_secrets(cs)
    assert f.rule == "existing-secret"
    item = {"severity": "medium", "source": "Knowledge graph", "rule": "existing-secret", "fingerprint": "x"}
    assert not gate(_doc([], regressions=[item]), "low")


@pytest.mark.parametrize("path", ["appsettings.json", "web.config", "src/A.cs"])
def test_1b_redaction_property_on_whole_bom_file(path):
    text = SECRET_JSON_HEAD + "\n" + "\n".join(PROPERTY_LINES)   # BOM, multi-line, no trailing newline
    masked = redact(text)
    values = [v for line in text.splitlines() for _k, v in _line_hits(line, path)]
    assert values
    for v in values:
        assert v not in masked, v
