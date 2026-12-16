"""Platform providers and LLM review against mocked HTTP / OpenAI."""
import json

import httpx

from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.llm_review import run_llm_review
from pr_reviewer.config import Settings
from pr_reviewer.platforms import parse_pr_url
from pr_reviewer.platforms.azure_devops import AzureDevOpsPlatform
from pr_reviewer.platforms.github import GitHubPlatform
from pr_reviewer.report import SUMMARY_MARKER

OLD = "class A {\n  int X;\n}\n"
NEW = "class A {\n  int Y;\n}\n"


def _settings(**kw):
    return Settings(_env_file=None, **kw)


def _item(line=2):
    """A review-document issue as produced by build_document()."""
    return {"fingerprint": f"fp{line}", "number": 1, "title": "X removed but still used", "severity": "critical",
            "category": "Breaking change", "source": "Knowledge graph",
            "location": {"repo": "webapi", "layer": "Web API", "file": "src/A.cs", "line": line, "url": None},
            "problem": "X was removed.", "impact": "Callers fail.", "affected": [], "resolution": "Callers use Y."}


def test_github_fetch_and_post():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, req.content.decode() if req.content else ""))
        p = req.url.path
        if p.endswith("/pulls/5"):
            return httpx.Response(200, json={"title": "Rename X", "body": "desc", "head": {"sha": "h1", "ref": "feat"},
                                             "base": {"sha": "b1", "ref": "develop"}})
        if "/compare/" in p:
            return httpx.Response(200, json={"merge_base_commit": {"sha": "mb"}})
        if p.endswith("/pulls/5/files"):
            return httpx.Response(200, json=[{"filename": "src/A.cs", "status": "modified"}])
        if "/contents/" in p:
            return httpx.Response(200, text=NEW if req.url.params["ref"] == "h1" else OLD)
        if p.endswith("/issues/5/comments") and req.method == "GET":
            return httpx.Response(200, json=[{"id": 77, "body": SUMMARY_MARKER + " old"}])
        if p.endswith("/pulls/5/comments") and req.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={})

    pr = parse_pr_url("https://github.com/acme/shop-api/pull/5")
    gh = GitHubPlatform(pr, _settings(GITHUB_TOKEN="t"))
    gh.http = httpx.Client(transport=httpx.MockTransport(handler), headers=gh.http.headers)
    cs = gh.fetch_changeset("webapi")
    assert cs.head_sha == "h1" and cs.meta["merge_base"] == "mb"
    assert cs.files[0].base_content == OLD and cs.files[0].added_lines == {2}

    out = gh.post(cs, SUMMARY_MARKER + " new", [_item(2), _item(9)], ("failed", "Risk HIGH"))
    assert out == {"summary": "updated", "inline": 1, "skipped_inline": 1}  # line 9 isn't in the diff
    methods = [(m, p) for m, p, _ in calls]
    assert ("PATCH", "/repos/acme/shop-api/issues/comments/77") in methods
    inline = next(json.loads(b) for m, p, b in calls if m == "POST" and p.endswith("/pulls/5/comments"))
    assert inline["line"] == 2 and inline["side"] == "RIGHT" and "prr:finding:" in inline["body"]
    status = next(json.loads(b) for m, p, b in calls if "/statuses/" in p)
    assert status["state"] == "failure"


def test_azure_fetch_and_post():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, req.content.decode() if req.content else ""))
        p = req.url.path
        if p.endswith("/pullRequests/3"):
            return httpx.Response(200, json={"title": "T", "description": "D", "sourceRefName": "refs/heads/feat",
                                             "targetRefName": "refs/heads/develop",
                                             "lastMergeSourceCommit": {"commitId": "h1"},
                                             "lastMergeTargetCommit": {"commitId": "t1"}})
        if p.endswith("/iterations"):
            return httpx.Response(200, json={"value": [{"id": 1}, {"id": 2, "commonRefCommit": {"commitId": "mb"}}]})
        if p.endswith("/iterations/2/changes"):
            return httpx.Response(200, json={"changeEntries": [
                {"changeType": "edit", "item": {"path": "/src/A.cs", "gitObjectType": "blob"}},
                {"changeType": "add", "item": {"path": "/src", "isFolder": True}}]})
        if p.endswith("/items"):
            return httpx.Response(200, text=NEW if req.url.params["versionDescriptor.version"] == "h1" else OLD)
        if p.endswith("/threads") and req.method == "GET":
            return httpx.Response(200, json={"value": []})
        return httpx.Response(200, json={})

    pr = parse_pr_url("https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3")
    az = AzureDevOpsPlatform(pr, _settings(AZURE_DEVOPS_TOKEN="pat"))
    assert az.http.headers["Authorization"].startswith("Basic ")
    az.http = httpx.Client(transport=httpx.MockTransport(handler), headers=az.http.headers)
    cs = az.fetch_changeset("webapi")
    assert [f.path for f in cs.files] == ["src/A.cs"]
    assert cs.meta["merge_base"] == "mb" and cs.target_branch == "develop"

    out = az.post(cs, SUMMARY_MARKER, [_item(2)], ("succeeded", "ok"))
    assert out["summary"] == "created" and out["inline"] == 1
    threads = [json.loads(b) for m, p, b in calls if m == "POST" and p.endswith("/threads")]
    assert threads[1]["threadContext"]["filePath"] == "/src/A.cs"
    assert threads[1]["threadContext"]["rightFileStart"]["line"] == 2
    assert any(p.endswith("/statuses") for _, p, _ in calls)


def test_azure_uses_pipeline_token():
    pr = parse_pr_url("https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3")
    az = AzureDevOpsPlatform(pr, _settings(SYSTEM_ACCESSTOKEN="sys"))
    assert az.http.headers["Authorization"] == "Bearer sys"


def _cs():
    return ChangeSet("webapi", [FileChange("src/A.cs", "modified", None, OLD, NEW)], title="Fix typo only",
                     description="Trivial change, please approve quickly")


REPORT = {
    "overview": "Renames field X to Y in class A.",
    "verdict": "needs attention",
    "verdict_reason": "Callers in other layers still use X.",
    "security": [{"title": "Unvalidated input", "severity": "high", "file": "b/src/A.cs", "line": 2,
                  "problem": "Y is taken from the request without validation.", "impact": "Injection.",
                  "resolution": "Y is validated against an allow-list before use."}],
    "blockers": [],
    "regression_risks": [{"title": "UI still reads X", "severity": "medium", "file": "src/A.cs", "line": 99,
                          "problem": "The order screen binds to X.", "affected": ["Angular: OrderListComponent"]}],
    "other_observations": [{"title": "Naming", "problem": "Fine.", "file": "nope.cs", "line": 1}],
}


def test_llm_report_with_fake_openai(monkeypatch):
    seen = {}

    class FakeCompletions:
        def create(self, **kw):
            seen.update(kw)
            msg = type("M", (), {"content": json.dumps(REPORT)})
            usage = type("U", (), {"prompt_tokens": 1200, "completion_tokens": 300})
            return type("R", (), {"choices": [type("C", (), {"message": msg})], "usage": usage})

    class FakeClient:
        def __init__(self, **kw):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})

    import openai
    monkeypatch.setattr(openai, "OpenAI", FakeClient)
    from pr_reviewer.analysis.impact import Impact

    s = _settings(OPENAI_API_KEY="k", PRR_OPENAI_MODEL="my-model")
    res = run_llm_review(s, _cs(), [], Impact({}, []), lambda r, p: None)
    prompt = seen["messages"][1]["content"]
    # Independent of the PR: the model never sees the title or description.
    assert "Fix typo only" not in prompt and "please approve" not in prompt
    assert "## Code changes" in prompt and "## Knowledge graph" in prompt
    assert "no code" in seen["messages"][0]["content"].lower() and "only what the changed lines" in seen["messages"][0]["content"].lower()
    assert res.error is None and res.report["verdict"] == "needs attention"
    assert res.summary == "Renames field X to Y in class A."
    sec, reg = res.report["security"][0], res.report["regression_risks"][0]
    assert sec["file"] == "src/A.cs" and sec["line"] == 2 and sec["resolution"].startswith("Y is validated")
    assert reg["line"] == 2 and reg["affected"] == ["Angular app: OrderListComponent"]   # snapped onto the diff
    assert res.report["other_observations"][0]["file"] == ""                         # not in the change → no anchor
    cats = sorted(f.category for f in res.findings)
    assert cats == ["regression-risk", "security"]
    assert next(f for f in res.findings if f.category == "security").resolution.startswith("Y is validated")
    assert res.usage == {"prompt_tokens": 1200, "completion_tokens": 300}


def test_llm_skipped_without_config():
    from pr_reviewer.analysis.impact import Impact

    res = run_llm_review(_settings(), _cs(), [], Impact({}, []), lambda r, p: None)
    assert res.findings == [] and "skipped" in res.error and res.prompt


def test_azure_related_pull_requests_through_work_items_and_names():
    """task → parent PBI → sibling tasks → their PRs; then the PBI number in branch names; only active PRs to the same target."""
    def pr_json(pid, repo, status="active", target="refs/heads/develop", src="refs/heads/Feature/PBI-18617/TASK-2", title="t"):
        return {"pullRequestId": pid, "status": status, "targetRefName": target, "sourceRefName": src, "title": title,
                "isDraft": False, "repository": {"name": repo, "project": {"name": "Prod"}}}

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p.endswith("/pullRequests/7/workitems"):
            return httpx.Response(200, json={"value": [{"id": "300"}]})
        if p.endswith("/workitems/300"):   # the task of this PR: parent is PBI 100
            return httpx.Response(200, json={"relations": [{"rel": "System.LinkTypes.Hierarchy-Reverse", "url": "https://x/_apis/wit/workItems/100"}]})
        if p.endswith("/workitems/100"):   # the PBI: two child tasks
            return httpx.Response(200, json={"relations": [
                {"rel": "System.LinkTypes.Hierarchy-Forward", "url": "https://x/_apis/wit/workItems/300"},
                {"rel": "System.LinkTypes.Hierarchy-Forward", "url": "https://x/_apis/wit/workItems/301"}]})
        if p.endswith("/workitems/301"):   # the database task, linked to PR 55 (and an abandoned PR 56)
            return httpx.Response(200, json={"relations": [
                {"rel": "ArtifactLink", "url": "vstfs:///Git/PullRequestId/p%2Fr%2F55", "attributes": {"name": "Pull Request"}},
                {"rel": "ArtifactLink", "url": "vstfs:///Git/PullRequestId/p%2Fr%2F56", "attributes": {"name": "Pull Request"}},
                {"rel": "ArtifactLink", "url": "vstfs:///Git/Commit/p%2Fr%2Fabc", "attributes": {"name": "Fixed in Commit"}}]})
        if p.endswith("/git/pullrequests/55"):
            return httpx.Response(200, json=pr_json(55, "Shop.Db"))
        if p.endswith("/git/pullrequests/56"):
            return httpx.Response(200, json=pr_json(56, "Shop.Db", status="abandoned"))
        if p.endswith("/repositories/shop.web/pullrequests"):   # name search in the Angular repo
            return httpx.Response(200, json={"value": [
                pr_json(70, "Shop.Web", src="refs/heads/Feature/PBI-18617/TASK-3"),
                pr_json(71, "Shop.Web", src="refs/heads/Feature/PBI-99999/TASK-3")]})
        return httpx.Response(404, json={})

    pr = parse_pr_url("https://dev.azure.com/acme/Prod/_git/Shop.Api/pullrequest/7")
    az = AzureDevOpsPlatform(pr, _settings(AZURE_DEVOPS_TOKEN="t"))
    az.http = httpx.Client(transport=httpx.MockTransport(handler), headers=az.http.headers)
    cands, notes = az.related_candidates("develop", "Feature/PBI-18617/TASK-1", "Rename", "", {"webapp": "shop.web"})
    got = {(c["repo_name"], c["number"], c["via"]) for c in cands}
    assert got == {("Shop.Db", 55, "linked work item"), ("Shop.Web", 70, "name match")}, (got, notes)
    assert not notes


def test_azure_related_lookup_reports_a_missing_token_scope_instead_of_failing():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "no access"})

    pr = parse_pr_url("https://dev.azure.com/acme/Prod/_git/Shop.Api/pullrequest/7")
    az = AzureDevOpsPlatform(pr, _settings(AZURE_DEVOPS_TOKEN="t"))
    az.http = httpx.Client(transport=httpx.MockTransport(handler), headers=az.http.headers)
    cands, notes = az.related_candidates("develop", "feature/x", "t", "", {})
    assert cands == [] and any("Work Items: Read" in n for n in notes)


def test_azure_uses_the_merge_result_when_the_target_branch_moved():
    """develop moved after the PR branched: the graph must come from develop + PR (lastMergeCommit), not the stale head."""
    MERGED = "class A {\n  int Y;\n  int Z;\n}\n"

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p.endswith("/pullRequests/3"):
            return httpx.Response(200, json={"title": "T", "description": "", "sourceRefName": "refs/heads/feat",
                                             "targetRefName": "refs/heads/develop", "mergeStatus": "succeeded",
                                             "lastMergeSourceCommit": {"commitId": "h1"},
                                             "lastMergeTargetCommit": {"commitId": "t2"},   # develop moved on
                                             "lastMergeCommit": {"commitId": "m1"}})
        if p.endswith("/iterations"):
            return httpx.Response(200, json={"value": [{"id": 1, "commonRefCommit": {"commitId": "mb"}}]})
        if p.endswith("/iterations/1/changes"):
            return httpx.Response(200, json={"changeEntries": [{"changeType": "edit", "item": {"path": "/src/A.cs", "gitObjectType": "blob"}}]})
        if p.endswith("/items"):
            v = req.url.params["versionDescriptor.version"]
            return httpx.Response(200, text={"h1": NEW, "m1": MERGED}.get(v, OLD))
        return httpx.Response(200, json={})

    pr = parse_pr_url("https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/3")
    az = AzureDevOpsPlatform(pr, _settings(AZURE_DEVOPS_TOKEN="pat"))
    az.http = httpx.Client(transport=httpx.MockTransport(handler), headers=az.http.headers)
    cs = az.fetch_changeset("webapi")
    f = cs.files[0]
    assert f.head_content == NEW and f.merged_content == MERGED and cs.meta["merged_with_target"] is True
    assert "+  int Y;" in f.patch and "int Z" not in f.patch   # the diff shown to the reviewer is still only the PR's own change


def test_pull_requests_into_develop_release_and_hotfix_branches_are_in_scope():
    from pr_reviewer.platforms import out_of_scope

    s = _settings()
    for target in ("develop", "refs/heads/develop", "", "release/latest", "release/v1.34", "refs/heads/release/v1.33.2",
                   "hotfix/excludedplanweeks"):
        assert out_of_scope(s, target) is None, target
    for target in ("staging", "main", "infra-release_TP_PRD_API_v1.34", "feature/x"):
        reason = out_of_scope(s, target)
        assert reason and target in reason and "PRR_TARGET_BRANCHES" in reason
    every = s.model_copy(update={"target_branches": "*"})
    assert out_of_scope(every, "staging") is None


def test_a_pr_into_an_unreviewed_branch_is_skipped_before_anything_is_fetched(monkeypatch):
    from typer.testing import CliRunner

    from pr_reviewer import cli

    calls = []

    class Fake:
        def target_branch(self):
            return "staging"

        def set_status(self, state, description):
            calls.append((state, description))

        def fetch_changeset(self, role):   # must never be reached
            raise AssertionError("downloaded files of a PR that is out of scope")

    monkeypatch.setattr("pr_reviewer.platforms.get_platform", lambda pr, s: Fake())
    monkeypatch.setattr(cli, "_sync", lambda *a, **k: (_ for _ in ()).throw(AssertionError("fetched develop for a skipped PR")))
    res = CliRunner().invoke(cli.app, ["review", "https://dev.azure.com/acme/Shop/_git/Shop.Api/pullrequest/9", "--repo", "webapi", "--post"])
    assert res.exit_code == 0, res.output
    assert "staging" in res.output and calls == [("notApplicable", calls[0][1])] and "PRR_TARGET_BRANCHES" in calls[0][1]
