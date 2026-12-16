"""Fixes from the accuracy check of the AI + graph comments on the test branches (2026-12-01)."""
from pathlib import Path

from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.impact import Impact
from pr_reviewer.analysis.llm_review import _anchor, build_prompt, normalize_report, team_rules
from pr_reviewer.analysis.rules import Finding, RuleContext, missing_permission
from pr_reviewer.analysis.sqlproj import sqlproj_gaps
from pr_reviewer.config import Settings
from pr_reviewer.graph.model import KnowledgeGraph, Node
from pr_reviewer.indexers import index_file
from pr_reviewer.report.document import _duplicate_of_graph

CTRL = "src/Shop.Api/Controllers/OrdersController.cs"
ORDERS = "Tables/Orders.sql"


def _rules(result, rule):
    return [f for f in result.findings if f.rule == rule]


# ── .sqlproj: new objects must be listed ────────────────────────────────────────────────────────────────────────
PROJ = '<Project><ItemGroup>\n  <Build Include="Tables\\Orders.sql" />\n{extra}</ItemGroup></Project>'


def _db_cs(proj: str, path="Tables/NewThing.sql"):
    return ChangeSet("database", [FileChange("Shop.Db.sqlproj", "modified", None, PROJ.format(extra=""), proj),
                                  FileChange(path, "added", None, None, "CREATE TABLE dbo.NewThing (Id INT NOT NULL);")])


def test_new_table_missing_from_sqlproj_is_flagged():
    s = Settings(_env_file=None)
    out = sqlproj_gaps(s, _db_cs(PROJ.format(extra="")), {})
    assert [f.rule for f in out] == ["sqlproj-missing"] and out[0].severity == "high"
    assert "Tables/NewThing.sql" in out[0].title and "never deployed" in out[0].title
    assert 'Build Include="Tables\\NewThing.sql"' in out[0].resolution


def test_listed_table_or_sdk_style_project_is_fine():
    s = Settings(_env_file=None)
    assert sqlproj_gaps(s, _db_cs(PROJ.format(extra='  <Build Include="Tables\\NewThing.sql" />\n')), {}) == []
    assert sqlproj_gaps(s, _db_cs('<Project Sdk="Microsoft.Build.Sql"></Project>'), {}) == []
    # a release script is not an object definition: not required as a Build item
    assert sqlproj_gaps(s, _db_cs(PROJ.format(extra=""), "Releases/1_36/x.sql"), {}) == []


def test_sqlproj_on_the_baseline_is_used_when_the_pr_does_not_change_it(ws):
    ws.merge_to_develop_remotely("database", {"Shop.Db.sqlproj": PROJ.format(extra="")})
    ws.change("database", {"Tables/NewThing.sql": "CREATE TABLE dbo.NewThing (Id INT NOT NULL);"})
    result = ws.review("database")
    assert [f.file for f in _rules(result, "sqlproj-missing")] == ["Tables/NewThing.sql"]


# ── new endpoint without the house permission attribute ─────────────────────────────────────────────────────────
def _ep(i, attrs, file="C.cs", cls="ThingsController"):
    return Node(f"api:GET /api/things/{i}", "api_endpoint", f"GET /api/things/{i}", "webapi", file, 10 + i, 12 + i, "s",
                {"attributes": attrs, "controller_class": cls, "action": f"A{i}"})


def _perm_ctx(new_attrs, class_attrs=(), share=1.0):
    g0, g1 = KnowledgeGraph(), KnowledgeGraph()
    for i in range(20):
        n = _ep(i, ["httpget", "haspermission"] if i < share * 20 else ["httpget"])
        g0.add_node(n)
        g1.add_node(n)
    t = Node("cs:type:NewController", "cs_type", "NewController", "webapi", "New.cs", 1, 50, "t",
             {"attributes": list(class_attrs)})
    g1.add_node(t)
    g1.add_node(_ep(99, new_attrs, file="New.cs", cls="NewController"))
    cs = ChangeSet("webapi", [FileChange("New.cs", "added", None, None, "class NewController {}")])
    return RuleContext(g0, g1, {}, Impact({}, []), cs)


def test_new_endpoint_without_permission_is_flagged():
    out = list(missing_permission(_perm_ctx(["httpget"])))
    assert len(out) == 1 and out[0].severity == "high" and out[0].category == "security"
    assert "20 of 20 existing endpoints (100%)" in out[0].message and "[HasPermission]" in out[0].message


def test_permission_on_action_or_controller_or_anonymous_is_fine():
    assert not list(missing_permission(_perm_ctx(["httpget", "haspermission"])))
    assert not list(missing_permission(_perm_ctx(["httpget"], class_attrs=["haspermission"])))
    assert not list(missing_permission(_perm_ctx(["httpget", "allowanonymous"])))


def test_no_house_rule_no_finding():
    assert not list(missing_permission(_perm_ctx(["httpget"], share=0.5)))    # only half the endpoints check it


def test_indexer_records_action_attributes_and_parameter_defaults():
    facts = index_file("webapi", "C.cs", """
using Microsoft.AspNetCore.Mvc;
[Route("api/[controller]")]
public class ThingsController : ControllerBase {
    [HttpGet("x")]
    [HasPermission(PermissionIds.A)]
    public IActionResult X([FromQuery] int page = 1, [FromQuery][BindRequired] int size = 0, string q = null, int y) => Ok();
}""")
    ep = next(n for n in facts.nodes if n.kind == "api_endpoint")
    assert "haspermission" in ep.attrs["attributes"]
    params = {p["name"]: p for p in ep.attrs["params"]}
    assert params["page"]["default"] and not params["page"]["required"]
    assert params["size"]["required"]
    assert not params["y"]["default"]


# ── a new optional query parameter is "verify", not "callers break" ─────────────────────────────────────────────
def test_new_optional_query_param_keeps_callers_working(ws):
    ws.change("webapi", {CTRL: ws.edit("webapi", CTRL, "public async Task<ActionResult<List<OrderDto>>> List()",
                                       "public async Task<ActionResult<List<OrderDto>>> List([FromQuery] int page)")})
    f = next(f for f in _rules(ws.review("webapi"), "endpoint-contract-change"))
    assert f.severity == "medium" and "existing callers still work" in f.title and "`page`" in f.message


def test_new_required_query_param_still_breaks_callers(ws):
    ws.change("webapi", {CTRL: ws.edit("webapi", CTRL, "public async Task<ActionResult<List<OrderDto>>> List()",
                                       "public async Task<ActionResult<List<OrderDto>>> List([FromQuery][BindRequired] int page)")})
    f = next(f for f in _rules(ws.review("webapi"), "endpoint-contract-change"))
    assert f.severity == "high"


# ── a release script dropping a used column names who uses it ───────────────────────────────────────────────────
def test_release_script_dropping_a_used_column_lists_its_users(ws):
    # SSDT layout: the definition file stays the truth, so the script's drop is not applied to the schema graph
    ws.settings = ws.settings.model_copy(update={"sql_layout": "ssdt"})
    ws.change("database", {"Releases/1_36/drop.sql": "ALTER TABLE [dbo].[Orders] DROP COLUMN [Status];\nGO\n"})
    f = next(f for f in _rules(ws.review("database"), "db-script-data-loss"))
    assert f.severity == "high" and "still use" in f.title
    assert {e.file for e in f.evidence} & {"src/Shop.Api/Data/Order.cs", "Procs/usp_InsertOrder.sql"}


# ── AI: team rules, line snapping, low items, duplicates ────────────────────────────────────────────────────────
def test_team_rules_reach_the_prompt(tmp_path: Path):
    (tmp_path / "common.md").write_text("- COMMON RULE")
    (tmp_path / "webapi.md").write_text("- API RULE")
    (tmp_path / "database.md").write_text("- DB RULE")
    s = Settings(_env_file=None, PRR_REVIEW_RULES=str(tmp_path))
    read = lambda repo, path: "- REPO RULE" if (repo, path) == ("webapi", ".prr/review-rules.md") else None  # noqa: E731
    rules = team_rules(s, "webapi", read)
    assert rules.index("COMMON RULE") < rules.index("API RULE") < rules.index("REPO RULE") and "DB RULE" not in rules
    cs = ChangeSet("webapi", [FileChange("A.cs", "modified", None, "a\n", "b\n")])
    prompt = build_prompt(cs, [], Impact({}, []), lambda *_: None, 60_000, {}, [], rules=rules)
    assert "## Team conventions" in prompt and "API RULE" in prompt


def test_shipped_rules_folder_is_found():
    rules = team_rules(Settings(_env_file=None), "database")
    assert "sqlproj" in rules and "DATETIME" in rules


def _fc():
    old = "".join(f"line {i}\n" for i in range(1, 11))
    new = old.replace("line 5\n", "line 5 changed\n")
    return ChangeSet("database", [FileChange("T.sql", "modified", None, old, new)])


def test_ai_line_next_to_the_change_snaps_to_the_changed_line():
    cs = _fc()
    assert _anchor(cs, "T.sql", 6) == ("T.sql", 5)      # context line one below the change
    assert _anchor(cs, "T.sql", 5) == ("T.sql", 5)
    assert _anchor(cs, "T.sql", 8) == ("T.sql", 8)      # 3 lines away: a real context line, kept


def test_low_ai_items_become_observations_and_lists_are_capped():
    vocab = ("alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar papa quebec "
             "romeo sierra tango uniform victor whiskey xray yankee zulu amber birch cedar dusk ember frost glade haze "
             "iris jade kelp lotus moss nectar opal pearl quartz raven slate thorn umber vapor willow xenon yarrow zinc "
             "acorn basil clover daisy elder fennel ginger heron ivory jasmine knoll lilac maple nettle olive poppy").split()
    item = lambda i, sev: {"title": f"{vocab[i * 4]} {vocab[i * 4 + 1]} issue", "severity": sev,  # noqa: E731
                           "problem": f"{vocab[i * 4 + 2]} {vocab[i * 4 + 3]} happens"}
    data = {"blockers": [item(0, "low"), item(1, "high")],
            "regression_risks": [item(i, "medium") for i in range(2, 10)] + [item(10, "low")]}
    r = normalize_report(data, _fc())
    assert [b["severity"] for b in r["blockers"]] == ["high"]
    assert len(r["regression_risks"]) == 5 and all(x["severity"] == "medium" for x in r["regression_risks"])
    assert {item(0, "low")["title"], item(10, "low")["title"]} <= {o["title"] for o in r["other_observations"]}


def _f(title, file, line, source, message=""):
    return Finding("x", "high", title, message, "database", file, line, source=source)


def test_ai_item_restating_a_graph_finding_is_dropped():
    graph = [_f("NOT NULL column `App.CpAttritionType.Code` added without a DEFAULT", "Tables/T.sql", 5, "graph")]
    assert _duplicate_of_graph(_f("App.CpAttritionType.Code is required but has no default", "Tables/T.sql", 6, "llm"), graph)
    assert _duplicate_of_graph(_f("Creation flows may fail", "", 0, "llm", "App.CpAttritionType.Code has no value"), graph)
    assert not _duplicate_of_graph(_f("Notes are capped at 1000 characters", "Tables/T.sql", 6, "llm",
                                      "App.PrrShiftHandover.Notes is NVARCHAR(1000)"), graph)


# ── an EF entity re-pointed at a table that doesn't exist ───────────────────────────────────────────────────────
CTX = "src/Shop.Api/Data/AppDbContext.cs"


ENT = "src/Shop.Api/Data/AuditEntry.cs"
ENT_SRC = ("using System.ComponentModel.DataAnnotations.Schema;\nnamespace Shop.Api.Data;\n"
           "[Table(\"Audits\", Schema = \"dbo\")]\npublic class AuditEntry { public int Id { get; set; } "
           "public string Note { get; set; } = \"\"; }\n")


def test_entity_repointed_to_a_missing_table_is_high(ws):
    from conftest import git

    # develop already has the entity AuditEntry mapped to the table dbo.Audits
    ws.merge_to_develop_remotely("database", {"Tables/Audits.sql": "CREATE TABLE [dbo].[Audits] (\n    [Id] INT NOT NULL,\n    [Note] NVARCHAR(50) NULL\n);\n"})
    ws.merge_to_develop_remotely("webapi", {ENT: ENT_SRC})
    git(ws.repo("webapi"), "pull", "-q", "origin", "develop")
    ws.change("webapi", {ENT: ws.edit("webapi", ENT, 'Table("Audits"', 'Table("AuditLog"')})
    result = ws.review("webapi")
    hits = _rules(result, "unresolved-ef_table")
    assert hits, [(f.rule, f.severity, f.title) for f in result.findings]
    f = hits[0]
    assert f.severity == "high" and f.category == "breaking-change"
    assert "auditlog" in f.title.lower() and "dbo.audits" in f.message.lower() and "invalid object name" in f.message
    assert "dbo.audits" in {e.name.lower() for e in f.evidence}
    assert f.pending      # a table rename normally arrives as a database PR: shown as waiting, not as a defect


def test_new_entity_without_a_table_stays_low(ws):
    ws.change("webapi", {"src/Shop.Api/Data/Keyless.cs": "namespace Shop.Api.Data;\npublic class Keyless { public int N { get; set; } }\n",
                         CTX: ws.edit("webapi", CTX, "public DbSet<Customer> Customers { get; set; } = null!;",
                                      "public DbSet<Customer> Customers { get; set; } = null!;\n    public DbSet<Keyless> Keyless { get; set; } = null!;")})
    found = _rules(ws.review("webapi"), "unresolved-ef_table")
    assert found and all(f.severity == "low" for f in found)
