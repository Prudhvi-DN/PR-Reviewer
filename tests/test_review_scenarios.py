"""End-to-end: develop baseline across three repos, then a PR in one of them."""
from pr_reviewer.builder import build_graph, load_facts
from pr_reviewer.analysis.engine import review
from pr_reviewer.builder import sync_baseline
from pr_reviewer.report import build_document, render_html, render_markdown


def _by_rule(result, rule):
    return [f for f in result.findings if f.rule == rule]


def _evidence_repos(finding):
    return {e.repo for e in finding.evidence}


def test_baseline_graph_links_all_layers(ws):
    g = build_graph(load_facts(ws.settings)).graph
    # Angular call → API endpoint
    call = next(n for n in g.by_kind("http_call") if n.attrs["method"] == "OrderService.getOrder")
    assert [e.dst for e in g.out_edges(call.id, "fetches")] == ["api:GET /api/orders/{}"]
    # TS model prop → C# DTO prop
    ts_status = next(n for n in g.by_kind("ts_prop") if n.attrs["owner"] == "OrderDto" and n.name == "status")
    assert [e.dst for e in g.out_edges(ts_status.id, "maps_field")] == ["cs:prop:Shop.Api.Models.OrderDto.Status"]
    # Template reads the TS prop (through `let o of orders$ | async` and the service return type)
    readers = {g.nodes[e.src].kind for e in g.in_edges(ts_status.id, "reads")}
    assert "ng_template" in readers
    # EF entity → table / column
    assert any(e.dst == "db:column:dbo.orders.status" for e in g.out_edges("cs:prop:Shop.Api.Data.Order.Status", "maps_to"))
    # Proc → column, C# → proc
    assert any(e.dst == "db:column:dbo.orders.status" for e in g.out_edges("db:object:dbo.usp_getordersummary"))
    assert any(e.dst == "db:object:dbo.usp_getordersummary"
               for e in g.out_edges("cs:method:Shop.Api.Services.OrderService.GetSummaryAsync"))


def test_api_dto_rename_breaks_angular(ws):
    path = "src/Shop.Api/Models/OrderDto.cs"
    ws.change("webapi", {path: ws.edit("webapi", path,
                                       'public string Status { get; set; } = "";\n    public decimal Total',
                                       'public string OrderStatus { get; set; } = "";\n    public decimal Total')})
    result = ws.review("webapi")
    broken = [f for f in _by_rule(result, "broken-reference") if "OrderDto.Status" in f.title]
    assert broken, render_markdown(build_document(result))
    f = broken[0]
    assert f.severity == "critical"
    assert "webapp" in _evidence_repos(f)
    assert any("order-list.component.html" in e.file for e in f.evidence)
    assert any(e.name == "OrderService.ToDto" for e in f.evidence)  # object initializer in the API itself
    assert "renamed" in f.title
    assert f.file == path and f.line > 0
    assert result.risk.level in ("high", "critical")


def test_db_column_rename_breaks_proc_and_ef(ws):
    ws.change("database", {"Migrations/V002__rename_status.sql":
                           "EXEC sp_rename 'dbo.Orders.Status', 'OrderStatus', 'COLUMN'\nGO\n"})
    result = ws.review("database")
    f = next(f for f in _by_rule(result, "broken-reference") if "Orders.Status" in f.title)
    names = {e.name for e in f.evidence}
    assert "dbo.usp_GetOrderSummary" in names
    assert "Order.Status" in names               # EF entity property (webapi)
    assert f.severity == "critical"
    assert f.file == "Migrations/V002__rename_status.sql" and f.line == 1


def test_not_null_column_without_default(ws):
    ws.change("database", {"Migrations/V002__region.sql":
                           "ALTER TABLE dbo.Orders ADD Region NVARCHAR(50) NOT NULL\nGO\n"})
    result = ws.review("database")
    f = _by_rule(result, "db-not-null-add")[0]
    assert f.severity == "high"
    assert any(e.name == "dbo.usp_InsertOrder" for e in f.evidence)
    assert any(e.name == "Order" for e in f.evidence)  # EF entity lacks the property


def test_alter_column_not_null_and_narrowing(ws):
    ws.change("database", {"Migrations/V002__status.sql":
                           "ALTER TABLE dbo.Orders ALTER COLUMN Status NVARCHAR(10) NOT NULL\nGO\n"})
    result = ws.review("database")
    assert _by_rule(result, "db-not-null")
    t = _by_rule(result, "db-type-change")[0]
    assert t.severity == "high" and "truncate" in t.message


def test_unique_constraint_needs_prod_verification(ws):
    ws.change("database", {"Migrations/V002__uq.sql":
                           "ALTER TABLE dbo.Customers ADD CONSTRAINT UQ_Customers_Email UNIQUE (Email)\nGO\n"})
    f = _by_rule(ws.review("database"), "db-unique-add")[0]
    assert "Verify in production" in f.message


def test_removed_endpoint_breaks_ui_call(ws):
    path = "src/Shop.Api/Controllers/OrdersController.cs"
    ws.change("webapi", {path: ws.edit("webapi", path, '[HttpGet("customer/{customerId}/summary")]',
                                       '[HttpGet("customers/{customerId}/order-summary")]')})
    result = ws.review("webapi")
    f = next(f for f in _by_rule(result, "broken-reference") if "summary" in f.title)
    assert f.severity == "critical"
    assert any(e.name.startswith("GET /orders/customer") for e in f.evidence)


def test_template_reads_missing_field(ws):
    path = "src/app/components/order-list/order-list.component.html"
    ws.change("webapp", {path: ws.edit("webapp", path, "{{ o.customerName }}", "{{ o.customer.email }}")})
    result = ws.review("webapp")
    f = _by_rule(result, "unresolved-template")[0]
    assert "o.customer.email" in f.title and f.severity == "high"
    assert f.line == 4


def test_ui_model_field_not_in_api(ws):
    path = "src/app/models/order.model.ts"
    ws.change("webapp", {path: ws.edit("webapp", path, "  customerName: string;\n}\n\nexport interface OrderSummary",
                                       "  customerName: string;\n  discount: number;\n}\n\nexport interface OrderSummary")})
    result = ws.review("webapp")
    f = _by_rule(result, "unresolved-api_field")[0]
    assert "discount" in f.title


def test_dto_type_change_incompatible_with_ui(ws):
    path = "src/Shop.Api/Models/OrderDto.cs"
    ws.change("webapi", {path: ws.edit("webapi", path, "public decimal Total { get; set; }\n    public string CustomerName",
                                       "public string Total { get; set; } = \"\";\n    public string CustomerName")})
    f = _by_rule(ws.review("webapi"), "dto-type-change")[0]
    assert f.severity == "high"


def test_interface_change_reaches_controller_and_ui(ws):
    path = "src/Shop.Api/Services/OrderService.cs"
    ws.change("webapi", {path: ws.edit("webapi", path, 'Status = "Pending"', 'Status = "New"')})
    result = ws.review("webapi")
    impacted = {i.node.id for i in result.impact.items.values()}
    assert "cs:method:Shop.Api.Controllers.OrdersController.Create" in impacted
    assert "api:POST /api/orders" in impacted
    assert not [f for f in result.findings if f.severity in ("critical", "high")]


def test_harmless_change_is_low_risk(ws):
    path = "src/app/services/order.service.ts"
    ws.change("webapp", {path: ws.edit("webapp", path, "isOpen(order: OrderDto): boolean {",
                                       "// open = not yet paid\n  isOpen(order: OrderDto): boolean {")})
    result = ws.review("webapp")
    assert not [f for f in result.findings if f.severity in ("critical", "high", "medium")]
    assert result.risk.level == "low"
    doc = build_document(result)
    assert doc["verdict"] == "No blocking issues found" and not doc["issues"]
    md = render_markdown(doc)
    assert md.startswith("<!-- prr:summary -->") and "## Code Review: No blocking issues found" in md


def test_pr_comment_is_actionable_and_clean(ws):
    path = "src/Shop.Api/Models/OrderDto.cs"
    ws.change("webapi", {path: ws.edit("webapi", path,
                                       'public string Status { get; set; } = "";\n    public decimal Total',
                                       'public string OrderStatus { get; set; } = "";\n    public decimal Total')})
    doc = build_document(ws.review("webapi"))
    assert doc["verdict"] == "Changes required"
    issue = doc["issues"][0]
    assert issue["severity"] == "critical" and issue["location"]["file"] == path
    assert "OrderDto.OrderStatus" in issue["resolution"] and "OrderDto.Status" in issue["resolution"]
    assert any(a["layer"] == "Angular app" for a in issue["affected"])
    md = render_markdown(doc)
    for part in ("### To fix", "**Fix:**", "**Affects:**", "Angular app"):
        assert part in md
    assert "```" not in md                                    # no code blocks in the comment
    assert not any(ord(ch) > 0x2600 for ch in md)             # no emoji / pictographs
    assert len(md) < 6000 and md.count("\n") < 60            # short enough to read
    assert "Changes required" in render_html(doc)


_PROBE = '''namespace Shop.Api.Services;

public abstract class BaseRepo<T> { public System.Threading.Tasks.Task<T> FindAsync(int id) => default!; }
public static class Limits
{
    public const int Max = 5;
    public static class Messages { public const string Bad = "x"; }
}
public class ProbeRepo : BaseRepo<Shop.Api.Models.OrderDto>
{
    private readonly int _cap = Limits.Max;
    public int Run(System.Collections.Generic.List<Shop.Api.Models.OrderDto> items)
    {
        int Local(int a) => a + 1;
        items.Add(null!);
        FindAsync(1);
        return Local(_cap) + Limits.Max + items.Count + Limits.Messages.Bad.Length;
    }
}
public class ProbeController : Microsoft.AspNetCore.Mvc.ControllerBase
{
    public object Get() => Ok("x");
}
'''


def test_new_code_using_inherited_members_constants_and_local_functions_is_not_flagged(ws):
    """Audit case: 38 of 44 findings were these constructs reported as 'member does not exist'."""
    ws.change("webapi", {"src/Shop.Api/Services/Probe.cs": _PROBE})
    result = ws.review("webapi")
    bad = [f.title for f in result.findings if f.rule.startswith("unresolved-member")]
    assert not bad, bad


def test_a_member_that_really_is_missing_on_a_closed_type_is_still_flagged(ws):
    src = _PROBE.replace("Limits.Max + items.Count", "Limits.Max + Limits.NoSuchConstant + items.Count")
    ws.change("webapi", {"src/Shop.Api/Services/Probe.cs": src})
    result = ws.review("webapi")
    titles = [f.title for f in result.findings if f.rule.startswith("unresolved-member")]
    assert any("Limits.NoSuchConstant" in t for t in titles), titles
    assert not any("Limits.Max" in t for t in titles)


# ── related pull requests: one feature, several repos ────────────────────────

_CALLER = '''using System.Data;
using Dapper;
namespace Shop.Api.Services;

public class ReportCaller
{
    private readonly IDbConnection _conn;
    public ReportCaller(IDbConnection conn) { _conn = conn; }
    public async Task<int> RunAsync()
    {
        var rows = await _conn.QueryAsync<int>("dbo.usp_NewReport", new { Id = 1 }, commandType: CommandType.StoredProcedure);
        return rows.Count();
    }
}
'''
_PROC = "CREATE OR ALTER PROCEDURE dbo.usp_NewReport\n    @Id INT\nAS\nBEGIN\n    SELECT @Id AS Id;\nEND\nGO\n"


def _missing_proc(result):
    return [f for f in result.findings if f.rule == "unresolved-sql_proc" and "usp_newreport" in f.title.lower()]


def test_api_pr_alone_waits_for_the_database_pr_instead_of_failing(ws):
    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    result = ws.review("webapi")
    hits = _missing_proc(result)
    assert hits and all(f.pending for f in hits), [f.title for f in result.findings]
    doc = build_document(result)
    assert doc["verdict"] == "Awaiting companion changes" and not doc["issues"] and doc["awaiting"]
    assert result.risk.score < 25                       # waiting items do not inflate the risk score
    md = render_markdown(doc)
    assert "Waiting on companion changes" in md and "usp_newreport" in md.lower()


def test_related_database_pr_resolves_the_reference_and_becomes_a_merge_dependency(ws):
    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    ws.change("database", {"Procs/usp_NewReport.sql": _PROC})
    result = ws.review("webapi", related=[ws.related("database", 101)])
    assert not _missing_proc(result), [f.title for f in result.findings]
    doc = build_document(result)
    assert doc["verdict"] != "Awaiting companion changes" and not doc["awaiting"]
    assert doc["related"][0]["role"] == "database" and doc["related"][0]["number"] == 101
    assert doc["dependencies"] and any("usp_NewReport" in n for n in doc["dependencies"][0]["provides"])
    md = render_markdown(doc)
    assert "Merge order" in md and "Merge **Database #101** first" in md and "Reviewed together with" in md


def test_related_pr_that_lacks_the_reference_makes_it_a_real_defect(ws):
    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    ws.change("database", {"Procs/usp_Other.sql": _PROC.replace("usp_NewReport", "usp_Other")})
    result = ws.review("webapi", related=[ws.related("database", 101)])
    hits = _missing_proc(result)
    assert hits and not any(f.pending for f in hits)    # a database PR exists and still lacks it: not "waiting"
    doc = build_document(result)
    assert doc["verdict"] == "Changes required" and any("usp_newreport" in i["title"].lower() for i in doc["issues"])


def test_the_pr_under_review_is_the_only_thing_judged(ws):
    """A related PR's own problems are not reported against this PR."""
    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    ws.change("database", {"Procs/usp_NewReport.sql": _PROC, "Procs/usp_Broken.sql": "CREATE PROCEDURE dbo.usp_Broken AS SELECT * FROM dbo.NoSuchTable;\nGO\n"})
    result = ws.review("webapi", related=[ws.related("database", 101)])
    assert not any("nosuchtable" in f.title.lower() for f in result.findings)


def test_pr_branch_behind_develop_is_not_blamed_for_other_peoples_changes(ws):
    """Audit case: a teammate added a class to develop after this PR branched; the PR's older copy of the file must not
    make that class look 'removed by this PR'."""
    path = "src/Shop.Api/Models/OrderDto.cs"
    original = (ws.repo("webapi") / path).read_text()
    ws.change("webapi", {path: ws.edit("webapi", path, "public decimal Total", "// total in cents\n    public decimal Total")})
    ws.merge_to_develop_remotely("webapi", {
        path: original + "\npublic static class Limits { public const int Max = 5; }\n",
        "src/Shop.Api/Services/UsesLimits.cs": "namespace Shop.Api.Services;\npublic class UsesLimits { public int Run() => Shop.Api.Models.Limits.Max; }\n"})
    sync_baseline(ws.settings)
    cs = ws.changeset("webapi")
    merged = cs.files[0].merged_content
    assert merged and "Limits" in merged and "total in cents" in merged          # both sides present
    assert "Limits" not in cs.files[0].head_content                             # the branch itself is stale
    result = review(ws.settings, cs, use_llm=False)
    assert not [f.title for f in result.findings if "Limits" in f.title], [f.title for f in result.findings]
    assert any("behind" in n for n in result.notes)


def test_an_ai_finding_never_decides_the_verdict_alone(ws):
    """Audit case: the model claimed 'Potential SQL Injection' (high) on code that has none; that must not turn the PR red."""
    from pr_reviewer.analysis.rules import Finding
    from pr_reviewer.report import gate

    path = "src/app/services/order.service.ts"
    ws.change("webapp", {path: ws.edit("webapp", path, "isOpen(order: OrderDto): boolean {",
                                       "// open = not yet paid\n  isOpen(order: OrderDto): boolean {")})
    result = ws.review("webapp")
    result.findings.append(Finding(rule="ai-security", severity="high", title="Potential SQL Injection", message="x",
                                   repo="webapp", file=path, line=1, source="llm", category="security", confidence=0.7))
    doc = build_document(result)
    assert doc["verdict"] != "Changes required" and not doc["issues"]
    ai = [i for i in doc["regressions"] if i["title"] == "Potential SQL Injection"]
    assert ai and ai[0]["source"] == "AI review"
    assert "AI-suggested" in render_markdown(doc)
    assert not gate(doc, "high")
