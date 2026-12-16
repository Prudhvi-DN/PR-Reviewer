"""After a review is posted, the related open PRs of the same feature are re-reviewed (one level, comment + status)."""
import pytest
from typer.testing import CliRunner

from pr_reviewer import cli, platforms
from pr_reviewer.analysis import engine
from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.impact import Impact
from pr_reviewer.analysis.risk import Risk
from pr_reviewer.config import get_settings
from pr_reviewer.related import RelatedPR

ORG = "https://dev.azure.com/acme/Shop/_git"
MAIN = f"{ORG}/Shop.Web/pullrequest/3"
API = f"{ORG}/Shop.Api/pullrequest/7"
DB = f"{ORG}/Shop.Db/pullrequest/9"


def _cs(role, number):
    return ChangeSet(role, [FileChange(f"src/F{number}.cs", "modified", None, "a\n", "b\n")], head_sha=f"h{number}",
                     url=f"pr{number}", target_branch="develop", meta={"iteration": number})


def _related(role, repo, number, url):
    return RelatedPR(role, number, repo, f"PR {number}", url, "linked work item", _cs(role, number))


@pytest.fixture
def world(monkeypatch):
    posts, syncs, reviewed, fail = [], [], [], set()

    class P:
        def __init__(self, pr):
            self.pr = pr

        def target_branch(self):
            return "develop"

        def fetch_changeset(self, role):
            return _cs(role, self.pr.number)

        def post(self, cs, summary, inline, status, current=None, llm_ok=True):
            if self.pr.number in fail:
                raise RuntimeError("HTTP 403 for that repository")
            posts.append((self.pr.number, summary, status))
            return {"summary": "updated", "inline": 0, "skipped_inline": 0}

    def fake_resolve(s, platform, cs, role, urls, auto, log):
        n = platform.pr.number
        if n == 3:
            return [_related("webapi", "Shop.Api", 7, API), _related("database", "Shop.Db", 9, DB)], []
        # each related PR finds the triggering PR (and the other sibling) again: must not cascade
        return [_related("webapp", "Shop.Web", 3, MAIN)], []

    def fake_review(s, cs, use_llm=True, log=None, related=None):
        reviewed.append(cs.url)
        return engine.ReviewResult(cs, [], Risk(0, "low"), Impact({}, []), {}, "", [], {}, {"called": False}, "")

    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: P(pr))
    monkeypatch.setattr(cli, "_sync", lambda s, offline, require=None: syncs.append(require))
    monkeypatch.setattr(engine, "review", fake_review)
    monkeypatch.setattr("pr_reviewer.related.resolve_related", fake_resolve)
    monkeypatch.delenv("PRR_RERUN_RELATED", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")       # the AI review is mandatory
    monkeypatch.setenv("PRR_OPENAI_MODEL", "test-model")
    get_settings.cache_clear()
    yield {"posts": posts, "syncs": syncs, "reviewed": reviewed, "fail": fail}
    get_settings.cache_clear()


def _run(*args):
    return CliRunner().invoke(cli.app, ["review", MAIN, "--repo", "webapp", *args])


def test_related_prs_are_rereviewed_once_with_a_note(world):
    r = _run("--post")
    assert r.exit_code == 0, r.output
    assert [n for n, _, _ in world["posts"]] == [3, 7, 9]          # one level: 7 and 9 do not re-trigger 3
    assert world["syncs"] == ["webapp"]                             # the baseline is synced once, by the main review
    main, api, db = (s for _, s, _ in world["posts"])
    assert "Re-reviewed automatically" not in main
    for summary in (api, db):
        assert "Re-reviewed automatically because related pull request #3 (Shop.Web) was updated" in summary
        assert "approvals are unchanged" in summary
    assert r.output.count("Code Review") <= 1                       # only the main report is printed


def test_a_failing_rereview_does_not_affect_the_others_or_the_result(world):
    world["fail"].add(7)
    r = _run("--post")
    assert r.exit_code == 0, r.output
    assert [n for n, _, _ in world["posts"]] == [3, 9]
    assert "could not be re-reviewed" in r.output and "403" in r.output


@pytest.mark.parametrize("args,env", [(("--post", "--no-rerun-related"), None), ((), None), (("--post",), "false")])
def test_rerun_can_be_switched_off_and_needs_post(world, monkeypatch, args, env):
    if env:
        monkeypatch.setenv("PRR_RERUN_RELATED", env)
        get_settings.cache_clear()
    r = _run(*args)
    assert r.exit_code == 0, r.output
    assert world["reviewed"] == ["pr3"]
    assert [n for n, _, _ in world["posts"]] == ([3] if "--post" in args else [])


def test_gate_still_applies_to_the_triggering_pr_only(world, monkeypatch):
    from pr_reviewer import report

    calls = []

    def fake_status(doc, fail_on):
        calls.append(1)
        return ("failed", "x") if len(calls) == 1 else ("succeeded", "ok")

    monkeypatch.setattr(report, "pr_status", fake_status)
    r = _run("--post", "--gate")
    assert r.exit_code == 2, r.output                              # the main PR failed: its build fails
    assert [n for n, _, _ in world["posts"]] == [3, 7, 9]           # re-reviews still ran before the gate exit


def test_a_too_large_pr_is_skipped_with_a_status_instead_of_reviewed(world, monkeypatch):
    statuses = []
    monkeypatch.setenv("PRR_MAX_CHANGED_FILES", "0")       # every change is "too large"
    get_settings.cache_clear()
    monkeypatch.setattr(platforms, "get_platform", lambda pr, s: type("P", (), {
        "target_branch": lambda self: "develop",
        "fetch_changeset": lambda self, role: _cs(role, 3),
        "set_status": lambda self, state, desc, iteration_id=None: statuses.append((state, desc, iteration_id)),
    })())
    r = _run("--post")
    assert r.exit_code == 0, r.output
    assert world["reviewed"] == [] and world["posts"] == []
    assert statuses and statuses[0][0] == "notApplicable" and "too large" in statuses[0][1] and statuses[0][2] == 3
    assert "right branch (develop)" in statuses[0][1]


def test_too_large_uses_a_cheap_bound_before_diffing():
    from pr_reviewer.config import Settings

    s = Settings(PRR_MAX_CHANGED_FILES=10, PRR_MAX_CHANGED_LINES=100)
    small = ChangeSet("webapi", [FileChange("a.cs", "modified", None, "x\n" * 30, "y\n" * 30)], target_branch="develop")
    assert s.too_large(small) == ""                                  # bound 62 ≤ 100: never diffed
    big = ChangeSet("webapi", [FileChange("a.cs", "added", None, None, "y\n" * 500)], target_branch="release/v1.34")
    msg = s.too_large(big)
    assert "too large" in msg and "501" in msg and "release/v1.34" in msg
    many = ChangeSet("webapi", [FileChange(f"f{i}.cs", "modified") for i in range(11)], meta={"too_large": True})
    assert "11 files" in s.too_large(many)


def test_local_changeset_reads_no_content_above_the_file_limit(tmp_path):
    import subprocess

    from pr_reviewer.analysis.changeset import changeset_from_git
    from pr_reviewer.gitio import GitRepo

    def git(*a):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a], cwd=tmp_path, check=True,
                       capture_output=True)
    git("init", "-q", "-b", "develop")
    (tmp_path / "a.txt").write_text("a\n")
    git("add", "-A"); git("commit", "-qm", "base")
    git("checkout", "-qb", "feature")
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_text("x\n")
    git("add", "-A"); git("commit", "-qm", "many")
    cs = changeset_from_git(GitRepo(tmp_path), "webapi", "develop", "feature", max_files=3)
    assert cs.meta["too_large"] and len(cs.files) == 5 and all(f.head_content is None for f in cs.files)
    cs = changeset_from_git(GitRepo(tmp_path), "webapi", "develop", "feature", max_files=10)
    assert not cs.meta.get("too_large") and all(f.head_content == "x\n" for f in cs.files)


def test_ai_review_is_mandatory(monkeypatch, tmp_path):
    """No switch turns the AI review off, and without OPENAI_API_KEY / PRR_OPENAI_MODEL no review runs."""
    from pr_reviewer.analysis.engine import AiNotConfigured, review
    from pr_reviewer.config import Settings
    from pr_reviewer.ui.server import App

    bare = Settings(_env_file=None, OPENAI_API_KEY="", PRR_OPENAI_MODEL="", PRR_GRAPH_PATH=str(tmp_path / "g.db"))
    assert "OPENAI_API_KEY and PRR_OPENAI_MODEL" in bare.ai_missing()
    assert Settings(_env_file=None, OPENAI_API_KEY="k", PRR_OPENAI_MODEL="m").ai_missing() == ""
    assert not hasattr(bare, "llm_enabled")                       # PRR_LLM_ENABLED is gone
    with pytest.raises(AiNotConfigured):
        review(bare, _cs("webapi", 1))

    monkeypatch.setattr(cli, "get_settings", lambda: bare)
    r = CliRunner().invoke(cli.app, ["review-local", "--repo", "webapi", "--head", "HEAD"])
    assert r.exit_code == 1 and "AI review is required" in r.output
    r = CliRunner().invoke(cli.app, ["review-local", "--repo", "webapi", "--no-llm"])
    assert r.exit_code != 0 and "No such option" in r.output       # the old opt-out no longer exists
    r = CliRunner().invoke(cli.app, ["review", MAIN, "--no-llm"])
    assert r.exit_code != 0 and "No such option" in r.output

    monkeypatch.setattr("pr_reviewer.ui.server.get_settings", lambda: bare)
    app = App.__new__(App)
    with pytest.raises(ValueError, match="AI review is required"):
        App.start(app, {"mode": "local", "repo": "webapi", "head": "HEAD"})


def test_pipeline_review_without_ai_reports_a_tool_error_on_the_pr(world, monkeypatch):
    from pr_reviewer.config import Settings

    bare = Settings(_env_file=None, OPENAI_API_KEY="", PRR_OPENAI_MODEL="")
    monkeypatch.setattr(cli, "get_settings", lambda: bare)
    reported = []
    monkeypatch.setattr(cli, "_report_failure", lambda s, url, msg, post, ctx: reported.append(msg))
    r = _run("--post")
    assert r.exit_code == 0, r.output                               # not blocking unless PRR_STRICT
    assert world["reviewed"] == [] and world["syncs"] == []         # refused before fetching anything
    assert reported and "AI review is required" in reported[0]
