"""Regression tests for the second review round (platform / secrets / cli / store / pipelines)."""
import json
import re
import threading
from pathlib import Path

import httpx
import pytest

from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.secrets import MASK, _line_hits, find_committed_secrets, redact
from pr_reviewer.config import Settings
from pr_reviewer.platforms import parse_pr_url
from pr_reviewer.platforms.azure_devops import AzureDevOpsPlatform
from pr_reviewer.platforms.github import GitHubPlatform

ROOT = Path(__file__).resolve().parents[1]


def _settings(**kw):
    return Settings(_env_file=None, **kw)


def _findings(path, text, allow=""):
    cs = ChangeSet("webapi", [FileChange(path, "added", None, None, text + "\n")])
    return find_committed_secrets(cs, allow=allow)


# ── 1. token host allowlist: decided only from the parsed host ──

NASTY = [
    "https://evil.com?x.visualstudio.com/p/_git/r/pullrequest/1",
    "https://evil.com#.visualstudio.com/p/_git/r/pullrequest/1",
    "https://evil.com#x.visualstudio.com/p/_git/r/pullrequest/1",
    "https://evil.com:443.visualstudio.com/p/_git/r/pullrequest/1",
    "https://evil.com:x.visualstudio.com/p/_git/r/pullrequest/1",
    "https://user@acme.visualstudio.com/p/_git/r/pullrequest/1",
    "https://evil.com@acme.visualstudio.com/p/_git/r/pullrequest/1",
    "https://acme.visualstudio.com@evil.com/p/_git/r/pullrequest/1",
    "https://u:p@dev.azure.com/o/p/_git/r/pullrequest/1",
    "https://evil.com\\.visualstudio.com/p/_git/r/pullrequest/1",
    "https://evil.com\\@dev.azure.com/o/p/_git/r/pullrequest/1",
    "https://dev.azure.com.evil.com/o/p/_git/r/pullrequest/1",
    "https://evil.com/dev.azure.com/o/p/_git/r/pullrequest/1",
    "https://a.b.visualstudio.com.evil.com/p/_git/r/pullrequest/1",
    "https://évil.visualstudio.com/p/_git/r/pullrequest/1",
    "https://xn--vil-bma.com/p/_git/r/pullrequest/1",
    "https://github.com.evil.com/o/r/pull/1",
    "https://evil.com/x?/github.com/o/r/pull/1",
    "https://evil.com#@github.com/o/r/pull/1",
    "https://github.com@evil.com/o/r/pull/1",
    "https://evil.com\\github.com/o/r/pull/1",
    "https://evil.com%2fgithub.com/o/r/pull/1",
    "https://tfs.corp.evil.com/tfs/C/P/_git/R/pullrequest/1",
    "https://evil.com?tfs.corp/tfs/C/P/_git/R/pullrequest/1",
    "https://user@tfs.corp/tfs/C/P/_git/R/pullrequest/1",
    "https://ghe.corp.evil.com/o/r/pull/1",
    "ftp://dev.azure.com/o/p/_git/r/pullrequest/1",
    "https://[::1]/o/p/_git/r/pullrequest/1",
]
ALLOWED_HOSTS = {"dev.azure.com", "tfs.corp", "github.com", "www.github.com", "api.github.com", "ghe.corp"}


@pytest.mark.parametrize("url", NASTY)
def test_r2_1_nasty_urls_never_send_a_token_elsewhere(url):
    try:
        pr = parse_pr_url(url, github_hosts=["ghe.corp"], azure_hosts=["tfs.corp"])
    except ValueError:
        return
    target = pr.org_url or pr.api_url
    host = httpx.URL(target + "/x/_apis").host
    assert host in ALLOWED_HOSTS or host.endswith(".visualstudio.com") and "evil" not in host, (url, target)
    assert "@" not in target and "?" not in target and "#" not in target


@pytest.mark.parametrize("url", NASTY[:5])
def test_r2_1_azure_request_goes_only_to_allowed_host(url):
    """End to end: whatever parse_pr_url returns, the Authorization header never reaches evil.com."""
    try:
        pr = parse_pr_url(url, azure_hosts=[], github_hosts=[])
    except ValueError:
        return
    p = AzureDevOpsPlatform(pr, _settings(AZURE_DEVOPS_TOKEN="PAT"))
    seen = []

    def h(req):
        seen.append(req.url.host)
        return httpx.Response(200, json={"targetRefName": "refs/heads/develop"})

    p.http = httpx.Client(transport=httpx.MockTransport(h), headers=p.http.headers)
    p.target_branch()
    assert all(s.endswith(".visualstudio.com") and "evil" not in s for s in seen)


def test_r2_1_normalised_hosts_and_origin():
    pr = parse_pr_url("https://DEV.AZURE.COM./Acme/Shop/_git/Api/pullrequest/4?_a=files")
    assert pr.org_url == "https://dev.azure.com/Acme" and pr.project == "Shop" and pr.number == 4
    vs = parse_pr_url("https://Acme.VisualStudio.com/DefaultCollection/Shop/_git/Api/pullrequest/2")
    assert vs.org_url == "https://acme.visualstudio.com/DefaultCollection"
    tfs = parse_pr_url("https://TFS.corp.:8443/tfs/Coll/Proj/_git/Repo/pullrequest/3", azure_hosts=["tfs.corp"])
    assert tfs.org_url == "https://tfs.corp:8443/tfs/Coll"
    gh = parse_pr_url("https://GitHub.com./a/b/pull/1/files")
    assert gh.web_url == "https://github.com" and gh.api_url == "https://api.github.com" and gh.number == 1
    ghe = parse_pr_url("https://ghe.corp:444/a/b/pull/9", github_hosts=["GHE.corp."])
    assert ghe.api_url == "https://ghe.corp:444/api/v3"


# ── 2. secret false positives in source code ──

CODE_NOT_SECRETS = [
    ("Constants.cs", 'public const string TokenExpired = "The token has expired.";'),
    ("Constants.cs", 'public const string InvalidPassword = "Password must be at least 8 characters";'),
    ("Constants.cs", 'public const string InvalidCurrentPassword = "Invalid current password.";'),
    ("Constants.cs", 'public const string Default_Pwd = "Default_Pwd";'),
    ("Constants.cs", 'public const string ForgotPwd = "ForgotPwd";'),
    ("Constants.cs", 'public const string ResetPassword = "Password";'),
    ("Constants.cs", 'public const string ErrorUsernameNotFoundInTokenClaims = "Username not found in token claims.";'),
    ("Constants.cs", 'public const string PasswordResetRoute = "api/auth/reset-password";'),
    ("Constants.cs", 'public const string ChangePasswordPath = "/account/change-password";'),
    ("Constants.cs", 'public const string PasswordKey = "reset_password_token";'),
    ("Constants.cs", 'public const string PasswordPolicyKey = "password-policy";'),
    ("Constants.cs", 'public const string PwdField = "user.password";'),
    ("i18n.ts", "  'Default_Pwd': 'Use Default Password',"),
    ("i18n.ts", "  'ResetToken': 'Reset Token Sent',"),
    ("config.ts", "  { key: 'Default_Pwd', value: 'Default_Pwd' },"),
    ("loader.ts", "  chasingDots: 'sk-chasing-dots-spinner-x',"),
    ("loader.ts", "  threeStrings: 'sk-three-strings-loader-2',"),
    ("loader.ts", "  'sk-folding-cube-spinner-container',"),
]


@pytest.mark.parametrize("path,line", CODE_NOT_SECRETS)
def test_r2_2_messages_labels_and_names_are_not_secrets(path, line):
    assert _line_hits(line, path) == [], line
    assert _findings(path, line) == []


AWS = "AKIA" + "Q3EXAMPLE7KEY4ZZ"
OPENAI = "sk-proj-" + "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7"
CODE_SECRETS = [
    ("Auth.cs", 'var password = "Hunter2024";'),
    ("Auth.cs", 'user.Password = "S3cr3t!x";'),
    ("Auth.cs", 'const string ApiToken = "q8ZtR2mX7pL4vN9wK3sB";'),
    ("Auth.cs", f'var key = "{AWS}";'),
    ("svc.ts", f"const k = '{OPENAI}';"),
    ("svc.ts", "const conn = 'Server=db;User Id=sa;Password=Pa55word!;';"),
]


@pytest.mark.parametrize("path,line", CODE_SECRETS)
def test_r2_2_real_code_secrets_still_critical(path, line):
    [f] = _findings(path, line)
    assert f.severity == "critical"


def test_r2_2_openai_key_shape_requires_mixed_case_and_digits():
    assert any(k == "OpenAI API key" for k, _ in _line_hits(f"x = '{OPENAI}'", "a.ts"))
    assert any(k == "OpenAI API key" for k, _ in _line_hits("x = 'sk-" + "aB3" * 8 + "'", "a.ts"))
    assert not any(k == "OpenAI API key" for k, _ in _line_hits("x = 'sk-" + "abcdefghij" * 3 + "'", "a.ts"))
    assert OPENAI not in redact(f"x = '{OPENAI}'")
    assert "sk-chasing-dots-spinner-x" in redact("chasingDots: 'sk-chasing-dots-spinner-x',")


def test_r2_2_config_secrets_unchanged():
    assert _findings("appsettings.json", '"Password": "correct horse battery"')
    assert _findings("pipeline.yml", "  AWS_SECRET_ACCESS_KEY: wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")


# ── 3. a PR cannot silence its own findings through .prr-secrets-allow ──

SECRET_JSON = '{\n "ApiKey": "Zk3vQ9pL2mX7wR4tY8uB"\n}\n'


def test_r2_3_pr_added_allowlist_is_not_applied():
    cs = ChangeSet("webapi", [FileChange(".prr-secrets-allow", "added", None, None, "*\n"),
                              FileChange("appsettings.json", "added", None, None, SECRET_JSON)])
    [f] = find_committed_secrets(cs)
    assert f.severity == "critical"


def test_r2_3_pr_edited_allowlist_uses_base_version():
    cs = ChangeSet("webapi", [FileChange(".prr-secrets-allow", "modified", None, "tests/**\n", "tests/**\n*.json\n"),
                              FileChange("appsettings.json", "added", None, None, SECRET_JSON),
                              FileChange("tests/fixture.json", "added", None, None, SECRET_JSON)])
    fs = find_committed_secrets(cs)
    assert [f.file for f in fs] == ["appsettings.json"]


def test_r2_3_engine_allowlist_comes_from_base_ref(tmp_path):
    from pr_reviewer.analysis.engine import _secrets_allowlist

    class Repo:
        def read_file(self, ref, path):
            assert ref == "origin/develop"
            return "tests/**\n"

    own = FileChange(".prr-secrets-allow", "modified", None, "tests/**\n", "*\n")
    cs = ChangeSet("webapi", [own])
    assert _secrets_allowlist(cs, Repo(), "origin/develop") == "tests/**\n"
    assert _secrets_allowlist(cs, None, "") == "tests/**\n"                 # base side of the PR's change
    added = ChangeSet("webapi", [FileChange(".prr-secrets-allow", "added", None, None, "*\n")])
    assert _secrets_allowlist(added, None, "") == ""


# ── 4. credentials in URLs (any key, or none) ──

URL_CASES = [
    ('  "ConnectionString": "mongodb://appuser:Sup3rS3cretPw@db.example.com:27017/app",', "Sup3rS3cretPw"),
    ('  "ConnectionStrings": { "Cache": "redis://:R3disPassw0rd@cache:6379/0" },', "R3disPassw0rd"),
    ('  "Bus": "amqp://svc:Rabb1tPw99@mq.local:5672/vhost",', "Rabb1tPw99"),
    ('  "Db": "postgres://app:PgPw_2024x@pg:5432/app",', "PgPw_2024x"),
    ('  "Sql": "sqlserver://sa:Sq1Pass!word@sql01:1433;database=app",', "Sq1Pass!word"),
    ('var url = "https://deploy:Gh7Tok3nzz@git.example.com/repo.git";', "Gh7Tok3nzz"),
]


@pytest.mark.parametrize("line,pw", URL_CASES)
def test_r2_4_url_userinfo_detected_and_redacted(line, pw):
    path = "Startup.cs" if line.startswith("var") else "appsettings.json"
    [f] = _findings(path, line)
    assert f.severity == "critical" and pw not in f.message
    red = redact(line)
    assert pw not in red and MASK in red
    assert "@" in red and "://" in red          # host and user stay readable


def test_r2_4_url_placeholders_not_flagged():
    assert _findings("appsettings.json", '"Db": "mongodb://user:${DB_PASS}@host/app"') == []
    assert _findings("appsettings.json", '"Db": "mongodb://db.example.com:27017/app"') == []


def test_r2_4_saved_json_and_prompt_masked():
    from pr_reviewer.analysis.llm_review import build_prompt
    from pr_reviewer.analysis.impact import Impact

    text = '{\n  "ConnectionString": "mongodb://appuser:Sup3rS3cretPw@db.example.com/app"\n}\n'
    cs = ChangeSet("webapi", [FileChange("appsettings.json", "added", None, None, text)])
    prompt = build_prompt(cs, [], Impact({}, []), lambda r, p: None, 60_000, {})
    assert "Sup3rS3cretPw" not in prompt


# ── 8. redact before truncating ──

def test_r2_8_patch_redacted_before_truncation():
    from pr_reviewer.analysis.engine import ReviewResult

    secret = "AIza" + "SyD" + "x" * 33
    line = f'const k = "{secret}";\n'
    h = FileChange("a.ts", "added", None, None, line).patch.index(secret)
    pad = "// filler line\n" * ((200_000 - 10 - h) // 16)        # each patch line: "+" + 15 chars
    cs = ChangeSet("webapp", [FileChange("a.ts", "added", None, None, pad + line)])
    i = cs.files[0].patch.index(secret)
    assert i < 200_000 < i + len(secret)           # the cut falls inside the secret
    from types import SimpleNamespace

    imp = SimpleNamespace(outside=lambda *_: [], items={}, seeds=[])
    risk = SimpleNamespace(to_dict=lambda: {})
    rr = ReviewResult(cs, [], risk, imp, {})
    patch = rr.to_dict(detailed=True)["files"][0]["patch"]
    assert "AIza" not in patch                       # no partial, unmasked prefix of the key


# ── 5. develop-fetch failure: message, pipeline result and exit code agree ──

def _fetch_fail_run(monkeypatch, strict: bool):
    import typer
    from typer.testing import CliRunner

    from pr_reviewer import cli, platforms
    from pr_reviewer.config import get_settings

    posted = []

    class P:
        def target_branch(self):
            return "develop"

        def post_error(self, message, blocking=False):
            posted.append((message, blocking))

        def fetch_changeset(self, role):
            raise AssertionError("reviewed with a stale baseline")

    def bad_sync(s, offline, require=None):
        raise typer.Exit(1)

    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: P())
    monkeypatch.setattr(cli, "_sync", bad_sync)
    monkeypatch.setenv("TF_BUILD", "True")
    if strict:
        monkeypatch.setenv("PRR_STRICT", "true")
    else:
        monkeypatch.delenv("PRR_STRICT", raising=False)
    get_settings.cache_clear()
    try:
        r = CliRunner().invoke(cli.app, ["review", "https://dev.azure.com/o/p/_git/r/pullrequest/1", "--repo", "webapi",
                                         "--post", "--gate"])
    finally:
        get_settings.cache_clear()
    return r, posted


def test_r2_5_fetch_failure_non_strict_is_a_tool_error(monkeypatch):
    r, posted = _fetch_fail_run(monkeypatch, strict=False)
    assert r.exit_code == 0
    assert "##vso[task.complete result=SucceededWithIssues;]" in r.output
    assert "result=Failed" not in r.output
    assert posted and posted[0][1] is False and "could not be fetched" in posted[0][0]


def test_r2_5_fetch_failure_strict_fails_everywhere(monkeypatch):
    r, posted = _fetch_fail_run(monkeypatch, strict=True)
    assert r.exit_code == 1
    assert "##vso[task.complete result=Failed;]" in r.output and "SucceededWithIssues" not in r.output
    assert "##vso[task.logissue type=error]" in r.output
    assert posted and posted[0][1] is True


def _azure_recorder(iterations=(1, 2, 7)):
    calls = []

    def h(req):
        body = json.loads(req.content) if req.content else None
        calls.append((req.method, req.url.path, body))
        if req.url.path.endswith("/iterations"):
            return httpx.Response(200, json={"value": [{"id": i} for i in iterations]})
        if req.url.path.endswith("/threads") and req.method == "GET":
            return httpx.Response(200, json={"value": []})
        return httpx.Response(200, json={})

    az = AzureDevOpsPlatform(parse_pr_url("https://dev.azure.com/acme/Shop/_git/Api/pullrequest/3"),
                             _settings(AZURE_DEVOPS_TOKEN="t"))
    az.http = httpx.Client(transport=httpx.MockTransport(h), headers=az.http.headers)
    return az, calls


@pytest.mark.parametrize("blocking,text", [(False, "not blocked"), (True, "blocked until the review is re-run")])
def test_r2_5_azure_error_comment_matches_policy(blocking, text):
    az, calls = _azure_recorder()
    az.post_error("boom", blocking=blocking)
    comment = next(b for m, p, b in calls if m == "POST" and p.endswith("/threads"))["comments"][0]["content"]
    assert text in comment
    if blocking:
        assert "not blocked" not in comment


def test_r2_5_github_error_comment_matches_policy():
    calls = []

    def h(req):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.method == "GET":
            return httpx.Response(200, json=[] if "comments" in req.url.path else {"head": {"sha": "abc"}})
        return httpx.Response(201, json={})

    gh = GitHubPlatform(parse_pr_url("https://github.com/a/b/pull/1"), _settings(GITHUB_TOKEN="t"))
    gh.http = httpx.Client(transport=httpx.MockTransport(h), headers=gh.http.headers)
    gh.post_error("boom", blocking=True)
    body = next(b for m, p, b in calls if m == "POST" and p.endswith("/comments"))["body"]
    assert "blocked until" in body and "not blocked" not in body


# ── 9e. error / notApplicable statuses carry the iteration ──

def test_r2_9e_post_error_status_has_iteration_id():
    az, calls = _azure_recorder()
    az.post_error("boom")
    status = next(b for m, p, b in calls if m == "POST" and p.endswith("/statuses"))
    assert status["state"] == "error" and status["iterationId"] == 7


def test_r2_9e_not_applicable_status_has_iteration_id(monkeypatch):
    from typer.testing import CliRunner

    from pr_reviewer import cli, platforms
    from pr_reviewer.config import get_settings

    az, calls = _azure_recorder()
    monkeypatch.setattr(az, "target_branch", lambda: "staging")
    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: az)
    get_settings.cache_clear()
    r = CliRunner().invoke(cli.app, ["review", "https://dev.azure.com/acme/Shop/_git/Api/pullrequest/3", "--repo",
                                     "webapi", "--post"])
    get_settings.cache_clear()
    assert r.exit_code == 0, r.output
    status = next(b for m, p, b in calls if m == "POST" and p.endswith("/statuses"))
    assert status["state"] == "notApplicable" and status["iterationId"] == 7


# ── 6. index runs are atomic for readers ──

def test_r2_6_reader_never_sees_half_updated_baseline(tmp_path):
    from pr_reviewer.graph.model import FileFacts
    from pr_reviewer.graph.store import FactStore

    db = tmp_path / "g.db"
    st = FactStore(db)
    for i in range(5):
        st.put(f"old{i}", FileFacts(repo="webapi", path=f"old{i}.cs"))
    st.set_json("base:webapi", {"commit": "OLD"})
    st.commit()
    st.close()

    writer = FactStore(db)
    reader = FactStore(db)
    for i in range(1200):                                   # well past the old 500-file batch
        writer.put(f"new{i}", FileFacts(repo="webapi", path=f"new{i}.cs"))
    writer.delete("webapi", [f"old{i}.cs" for i in range(5)])
    facts, meta = reader.snapshot(["base:webapi"])
    assert {f.path for f in facts} == {f"old{i}.cs" for i in range(5)} and meta["base:webapi"]["commit"] == "OLD"
    writer.set_json("base:webapi", {"commit": "NEW"})
    writer.commit()
    facts, meta = reader.snapshot(["base:webapi"])
    assert len(facts) == 1200 and meta["base:webapi"]["commit"] == "NEW"
    writer.close()
    reader.close()


def test_r2_6_failed_index_run_is_rolled_back(tmp_path):
    from pr_reviewer.graph.model import FileFacts
    from pr_reviewer.graph.store import FactStore

    db = tmp_path / "g.db"
    st = FactStore(db)
    for i in range(600):
        st.put(f"s{i}", FileFacts(repo="webapi", path=f"f{i}.cs"))
    st.close()                                              # no commit: the run failed
    assert FactStore(db).shas("webapi") == {}


# ── 7. pipeline variables reach the container ──

_PREDEFINED = {"TF_BUILD", "BUILD_BUILDID", "BUILD_BUILDURI", "SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", "SYSTEM_TEAMPROJECT",
               "GITHUB_ACTIONS", "GITHUB_API_URL", "GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"}


def _passthrough(text):
    """Names passed to docker as bare `-e NAME` (value from the step environment)."""
    return set(re.findall(r"-e ([A-Z_][A-Z0-9_]*)(?=\s)", text)) - _PREDEFINED


def _env_block(text, indent):
    m = re.search(rf"\n{' ' * indent}env:\n((?:{' ' * (indent + 2)}\S.*\n|\s*#.*\n)+)", text)
    assert m, "no env block"
    return dict(re.findall(rf"^{' ' * (indent + 2)}([A-Z_][A-Z0-9_]*):\s*(\S+)", m.group(1), re.M))


def test_r2_7_azure_template_maps_every_passed_variable():
    text = (ROOT / "pipelines/azure/pr-review-template.yml").read_text()
    env = _env_block(text, 4)
    for name in _passthrough(text):
        assert name in env, f"{name} is passed to docker but not mapped in the step env"
        expected = "$(System.AccessToken)" if name == "SYSTEM_ACCESSTOKEN" else f"$({name})"
        assert env[name] == expected, name


def test_r2_7_unexpanded_values_are_ignored_by_settings(monkeypatch):
    text = (ROOT / "pipelines/azure/pr-review-template.yml").read_text()
    defaults = _settings()
    for name in _passthrough(text) - {"SYSTEM_ACCESSTOKEN"}:
        monkeypatch.setenv(name, f"$({name})")
    s = _settings()
    for field in ("openai_api_key", "openai_model", "openai_base_url", "dev_db_connection", "git_fetch_token",
                  "repo_map", "strict", "inline_min_severity", "sql_layout", "azure_hosts",
                  "related_auto", "related_max"):
        assert getattr(s, field) == getattr(defaults, field), field


def test_r2_7_scripts_drop_empty_or_unexpanded_values():
    az = (ROOT / "pipelines/azure/pr-review-template.yml").read_text()
    gh = (ROOT / ".github/actions/pr-review/action.yml").read_text()
    for text in (az, gh):
        loop = re.search(r"for v in (.*?); do", text, re.S).group(1)
        names = set(re.findall(r"[A-Z_][A-Z0-9_]+", loop))
        assert _passthrough(text) - {"SYSTEM_ACCESSTOKEN"} <= names
    gh_env = _env_block(gh, 6)
    assert "PRR_GIT_FETCH_TOKEN" in gh_env and "PRR_STRICT" in gh_env


def test_r2_7_unexpanded_host_list_from_env_is_ignored(monkeypatch):
    monkeypatch.setenv("PRR_AZURE_HOSTS", "$(PRR_AZURE_HOSTS)")
    with pytest.raises(ValueError):
        parse_pr_url("https://tfs.corp/tfs/C/P/_git/R/pullrequest/1")


# ── 9. suspicions ──

def _ui_app(monkeypatch, tmp_path):
    from pr_reviewer.config import get_settings
    from pr_reviewer.ui import server

    monkeypatch.setenv("PRR_GRAPH_PATH", str(tmp_path / "graph.db"))
    get_settings.cache_clear()
    return server, server.App()


def test_r2_9a_job_dict_is_a_snapshot(monkeypatch, tmp_path):
    server, _app = _ui_app(monkeypatch, tmp_path)
    job = server.Job("j", {"mode": "pr", "pr_url": "u"}, "t")
    d = job.to_dict()
    job.steps["fetch"]["status"] = "running"
    job.steps["fetch"]["detail"] = {"x": 1}
    assert d["steps"][0]["status"] == "pending" and "detail" not in d["steps"][0]
    stop = threading.Event()

    def worker():
        i = 0
        while not stop.is_set():
            with job._lock:
                st = job.steps["graph"]
                st.clear() if i % 2 else st.update({f"k{j}": j for j in range(50)})
            i += 1

    t = threading.Thread(target=worker)
    t.start()
    try:
        for _ in range(300):
            json.dumps(job.to_dict(), default=str)
    finally:
        stop.set()
        t.join()


def test_r2_9b_option_like_refs_are_refused(monkeypatch, tmp_path):
    import subprocess

    from typer.testing import CliRunner

    from pr_reviewer import cli
    from pr_reviewer.analysis.changeset import changeset_from_git
    from pr_reviewer.config import get_settings
    from pr_reviewer.gitio import GitError, GitRepo, check_ref

    for bad in ("-x", "--output=/tmp/x", "--independent", "a b", ""):
        with pytest.raises(GitError):
            check_ref(bad)
    for ok in ("feature/x", "origin/develop", "HEAD", "abc123", "WORKTREE", "refs/heads/a-b"):
        assert check_ref(ok) == ok

    d = tmp_path / "r"
    d.mkdir()
    run = lambda *a: subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)
    run("init", "-q", "-b", "develop")
    run("config", "user.email", "a@b")
    run("config", "user.name", "a")
    (d / "a.txt").write_text("x\n")
    run("add", ".")
    run("commit", "-qm", "i")
    out = tmp_path / "pwned.txt"
    for head in (f"--output={out}", "--independent"):
        with pytest.raises(GitError, match="Invalid git ref"):
            changeset_from_git(GitRepo(d), "webapi", "develop", head)
    assert not out.exists()

    server, app = _ui_app(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="Invalid git ref"):
        app.start({"mode": "local", "repo": "webapi", "head": "--output=/tmp/x"})

    monkeypatch.setenv("PRR_WEBAPI_PATH", str(d))
    get_settings.cache_clear()
    r = CliRunner().invoke(cli.app, ["review-local", "--repo", "webapi", "--head", "--output=/tmp/x", "--offline"])
    get_settings.cache_clear()
    assert r.exit_code != 0 and "Invalid git ref" in r.output


def test_r2_9c_job_error_and_logs_are_redacted(monkeypatch, tmp_path):
    from pr_reviewer import platforms

    server, app = _ui_app(monkeypatch, tmp_path)
    secret = "Sup3rS3cretPw"

    def boom(pr, s):
        raise RuntimeError(f"fetch failed: https://bot:{secret}@dev.azure.com/acme/_git/x")

    monkeypatch.setattr(platforms, "get_platform", boom)
    job = server.Job("j9", {"mode": "pr", "pr_url": "https://dev.azure.com/acme/Shop/_git/Api/pullrequest/3"}, "t")
    app._run(job)
    assert job.status == "failed" and secret not in job.error and MASK in job.error
    saved = (app.history_dir / "j9.json").read_text()
    assert secret not in saved


def test_r2_9c_engine_step_error_is_redacted():
    """engine.step reports the redacted error to the UI progress callback."""
    import inspect

    from pr_reviewer.analysis import engine

    assert 'redact(str(exc))' in inspect.getsource(engine.review)


def test_r2_9d_related_search_pages_through_all_open_prs():
    calls = []

    def h(req):
        if req.url.path.endswith("/workitems"):
            return httpx.Response(200, json={"value": []})
        if req.url.path.endswith("/repositories/shop.web/pullrequests"):
            skip, top = int(req.url.params.get("$skip", 0)), int(req.url.params["$top"])
            calls.append((skip, top))
            total = 450
            n = max(0, min(top, total - skip))
            value = [{"pullRequestId": 1000 + skip + i, "status": "active", "targetRefName": "refs/heads/develop",
                      "sourceRefName": "refs/heads/feature/other", "title": "x", "repository": {"name": "shop.web"}}
                     for i in range(n)]
            if skip + n == total:   # the matching PR is on the last page
                value[-1]["sourceRefName"] = "refs/heads/feature/PBI-12345-web"
            return httpx.Response(200, json={"value": value})
        return httpx.Response(404, json={})

    az = AzureDevOpsPlatform(parse_pr_url("https://dev.azure.com/acme/Shop/_git/Api/pullrequest/3"),
                             _settings(AZURE_DEVOPS_TOKEN="t"))
    az.http = httpx.Client(transport=httpx.MockTransport(h), headers=az.http.headers)
    found, _notes = az.related_candidates("develop", "feature/PBI-12345-api", "", "", {"webapp": "shop.web"})
    assert [f["number"] for f in found] == [1449]
    assert calls == [(0, 200), (200, 200), (400, 200)]


def test_empty_env_values_fall_back_to_defaults(monkeypatch):
    from pr_reviewer.config import Settings
    for k in ("PRR_STRICT", "PRR_RELATED_MAX", "PRR_RELATED_AUTO", "PRR_FAIL_ON", "PRR_HISTORY_DAYS"):
        monkeypatch.setenv(k, "")
    s = Settings(_env_file=None)
    assert s.strict is False and s.related_max == 8 and s.fail_on == "high"
