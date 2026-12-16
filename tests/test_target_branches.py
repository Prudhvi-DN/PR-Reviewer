"""Pull requests into release branches are reviewed against that branch in every repo that has it."""
import pytest

from pr_reviewer.analysis.changeset import changeset_from_git
from pr_reviewer.analysis.engine import review
from pr_reviewer.builder import SyncError, load_facts, sync_baseline
from pr_reviewer.gitio import GitRepo

from conftest import git

REL = "release/v1.34"
DTO = "src/Shop.Api/Models/OrderDto.cs"
TPL = "src/app/components/order-list/order-list.component.html"
ORDER_ENTITY = "src/Shop.Api/Data/Order.cs"


def _release_branch(ws, role: str, files: dict | None = None) -> None:
    """Create `REL` on the origin of `role`, optionally with different content than develop."""
    path = ws.repo(role)
    git(path, "checkout", "-q", "-B", REL, "develop")
    for rel, content in (files or {}).items():
        (path / rel).write_text(content)
    git(path, "add", "-A")
    git(path, "commit", "-q", "--allow-empty", "-m", f"{REL} state")
    git(path, "push", "-q", "origin", REL)
    git(path, "checkout", "-q", "develop")


def _pr_into_release(ws, role: str, files: dict, branch: str = "feature-rel") -> object:
    path = ws.repo(role)
    git(path, "checkout", "-q", "-B", branch, f"origin/{REL}")
    for rel, content in files.items():
        (path / rel).write_text(content)
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "release fix")
    return changeset_from_git(GitRepo(path), role, f"origin/{REL}", branch)


def test_settings_for_a_release_branch(ws):
    s = ws.settings.model_copy(update={"dev_db_connection": "Server=x;Database=y", "base_ref": "origin/develop"})
    r = s.for_branch("refs/heads/release/v1.34")
    assert r.base_branch == REL and r.graph_path.name == "graph-release_v1.34.db"
    assert r.graph_path.parent == s.graph_path.parent and r.dev_db_connection == "" and r.base_ref == ""
    assert s.for_branch("develop") is s and s.for_branch("origin/develop") is s
    assert s.reviews_branch("release/latest") and s.reviews_branch("hotfix/x") and not s.reviews_branch("staging")


def test_api_pr_into_release_is_judged_against_the_release_code_of_the_other_repos(ws):
    # On develop the Angular list no longer shows `status`; on the release branch it still does.
    tpl = (ws.repo("webapp") / TPL).read_text()
    ws.merge_to_develop_remotely("webapp", {TPL: tpl.replace("{{ o.status }}", "").replace(
        ' [class.pending]="o.status === \'Pending\'"', "")})
    _release_branch(ws, "webapp")            # created from the local develop clone: still reads `status`
    _release_branch(ws, "webapi")
    _release_branch(ws, "database")
    dto = (ws.repo("webapi") / DTO).read_text()
    cs = _pr_into_release(ws, "webapi", {DTO: dto.replace("public string Status { get; set; } = \"\";\n    public decimal Total",
                                                          "public string OrderStatus { get; set; } = \"\";\n    public decimal Total")})
    s = ws.settings.for_branch(REL)
    report = sync_baseline(s, require="webapi")
    assert not report.missing and report.repos["webapp"]["ref"] == f"origin/{REL}"
    result = review(s, cs, use_llm=False)
    broken = [f for f in result.findings if f.rule == "broken-reference" and "OrderDto.Status" in f.title]
    assert broken and any(e.repo == "webapp" and "order-list" in e.file for e in broken[0].evidence)
    assert all("develop" not in n for n in result.notes if "reviewed as merged" in n)


def test_a_repo_without_the_target_branch_is_left_out_with_a_note(ws):
    _release_branch(ws, "webapp")
    _release_branch(ws, "webapi")             # no release branch in the database repo
    entity = (ws.repo("webapi") / ORDER_ENTITY).read_text()
    cs = _pr_into_release(ws, "webapi", {ORDER_ENTITY: entity.replace(
        "    public DateTime CreatedAt { get; set; }", "    public DateTime CreatedAt { get; set; }\n    public string Notes { get; set; } = \"\";")})
    s = ws.settings.for_branch(REL)
    report = sync_baseline(s, require="webapi")
    assert set(report.missing) == {"database"}
    assert not [k for k in load_facts(s) if k[0] == "database"]            # no stale facts stand in for it
    result = review(s, cs, use_llm=False)
    # EF property `Notes` has no column — but the database has no release branch, so that can't be judged
    assert not [f for f in result.findings if f.rule.startswith("unresolved-ef") or f.rule.startswith("unresolved-sql")]
    assert any("database" in n.lower() and REL in n for n in result.notes), result.notes


def test_the_prs_own_repo_must_have_its_target_branch(ws):
    _release_branch(ws, "webapp")
    with pytest.raises(SyncError):
        sync_baseline(ws.settings.for_branch(REL), require="webapi")


def test_each_branch_has_its_own_cache_and_develop_is_untouched(ws):
    before = {k: f.to_dict() for k, f in load_facts(ws.settings).items()}
    _release_branch(ws, "webapp", {TPL: "<p>{{ 'release only' }}</p>\n"})
    _release_branch(ws, "webapi")
    _release_branch(ws, "database")
    s = ws.settings.for_branch(REL)
    sync_baseline(s)
    assert s.graph_path.exists() and s.graph_path != ws.settings.graph_path
    assert {k: f.to_dict() for k, f in load_facts(ws.settings).items()} == before
    rel = load_facts(s)
    assert rel[("webapp", TPL)].to_dict() != before[("webapp", TPL)]


def test_index_and_audit_accept_a_branch(ws, monkeypatch):
    from typer.testing import CliRunner
    from pr_reviewer import cli
    for role in ("webapp", "webapi"):
        _release_branch(ws, role)
    monkeypatch.setattr(cli, "get_settings", lambda: ws.settings)
    r = CliRunner().invoke(cli.app, ["index", "--branch", f"refs/heads/{REL}"])
    assert r.exit_code == 0, r.output
    assert ws.settings.for_branch(REL).graph_path.exists()
    r = CliRunner().invoke(cli.app, ["audit", "--branch", REL, "--format", "json"])
    assert r.exit_code == 0 and "not audited" in r.output and "database" in r.output, r.output
