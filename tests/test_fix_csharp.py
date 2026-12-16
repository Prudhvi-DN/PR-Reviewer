"""Regression tests for C# indexer fixes (EF lambda config, records, nested types,
JSON attributes, endpoint routes, node lines, stored-procedure call data)."""
from __future__ import annotations

from pr_reviewer.indexers import index_file


def idx(src: str, path: str = "src/App/File.cs"):
    return index_file("webapi", path, src)


def by_id(facts) -> dict:
    return {n.id: n for n in facts.nodes}


def kind(facts, k: str) -> list:
    return [n for n in facts.nodes if n.kind == k]


def _norm_ef(ef: dict) -> dict:
    return {
        "tables": sorted((t["entity"], t["table"], t["schema"]) for t in ef.get("tables", [])),
        "columns": sorted((c["entity"], c["prop"], c["column"]) for c in ef.get("columns", [])),
        "entities": sorted(set(ef.get("entities", []))),
    }


# ── 1. EF Core configuration ──

def test_ef_lambda_entity_config_matches_chained_form():
    lam = idx("""namespace App;
public class Ctx : DbContext {
    protected override void OnModelCreating(ModelBuilder modelBuilder) {
        modelBuilder.Entity<Order>(entity => {
            entity.ToTable("tblOrder", "sales");
            entity.Property(e => e.OrderStatus).HasColumnName("Status");
        });
    }
}""")
    chained = idx("""namespace App;
public class Ctx : DbContext {
    protected override void OnModelCreating(ModelBuilder modelBuilder) {
        modelBuilder.Entity<Order>().ToTable("tblOrder", "sales");
        modelBuilder.Entity<Order>().Property(e => e.OrderStatus).HasColumnName("Status");
    }
}""")
    assert _norm_ef(lam.extra["ef"]) == _norm_ef(chained.extra["ef"])
    assert _norm_ef(lam.extra["ef"])["tables"] == [("Order", "tblOrder", "sales")]
    assert _norm_ef(lam.extra["ef"])["columns"] == [("Order", "OrderStatus", "Status")]


def test_ef_lambda_totable_ignores_strings_inside_nested_lambda():
    f = idx("""namespace App;
public class Ctx : DbContext {
    protected override void OnModelCreating(ModelBuilder b) {
        b.Entity<Order>(e => e.ToTable("Orders", t => t.HasTrigger("trg_x")));
    }
}""")
    assert _norm_ef(f.extra["ef"])["tables"] == [("Order", "Orders", "")]


def test_ef_entity_type_configuration_builder():
    f = idx("""namespace App;
public class OrderConfig : IEntityTypeConfiguration<Order> {
    public void Configure(EntityTypeBuilder<Order> builder) {
        builder.ToTable("tblOrder", "sales");
        builder.Property(o => o.OrderStatus).HasColumnName("Status");
    }
}""")
    ef = _norm_ef(f.extra["ef"])
    assert ef["tables"] == [("Order", "tblOrder", "sales")]
    assert ef["columns"] == [("Order", "OrderStatus", "Status")]


def test_ef_table_and_column_attributes():
    f = idx("""namespace App;
[Table("tblOrder", Schema = "sales")]
public class Order {
    [Column("Status")] public string OrderStatus { get; set; }
    [Column(TypeName = "decimal(18,2)")] public decimal Total { get; set; }
}""")
    ef = _norm_ef(f.extra["ef"])
    assert ef["tables"] == [("Order", "tblOrder", "sales")]
    assert "Order" in ef["entities"]
    n = by_id(f)
    assert n["cs:prop:App.Order.OrderStatus"].attrs["column"] == "Status"
    assert n["cs:prop:App.Order.Total"].attrs["column"] == ""  # TypeName is not a column name


# ── 2. Positional records ──

def test_positional_record_emits_properties_like_normal_properties():
    rec = idx("namespace App;\npublic record OrderDto(int Id, string Status);")
    cls = idx("namespace App;\npublic record OrderDto { public int Id { get; init; } public string Status { get; init; } }")
    r, c = by_id(rec), by_id(cls)
    for pid in ("cs:prop:App.OrderDto.Id", "cs:prop:App.OrderDto.Status"):
        assert pid in r, pid
        assert r[pid].kind == "cs_property"
        assert r[pid].sig == c[pid].sig
        assert r[pid].attrs == c[pid].attrs
    assert r["cs:prop:App.OrderDto.Status"].attrs["owner"] == "OrderDto"
    assert any(e.src == "cs:type:App.OrderDto" and e.dst == "cs:prop:App.OrderDto.Id" and e.kind == "contains"
               for e in rec.edges)


def test_record_class_and_struct_and_body_members():
    f = idx("""namespace App;
public record class A(int X);
public sealed record struct B(string Y);
public record C(int P) { public int Q { get; init; } }""")
    n = by_id(f)
    assert {"cs:prop:App.A.X", "cs:prop:App.B.Y", "cs:prop:App.C.P", "cs:prop:App.C.Q"} <= set(n)


def test_record_property_type_change_and_json_attr():
    a = by_id(idx('namespace App;\npublic record R(int Id, [property: JsonPropertyName("st")] string Status);'))
    b = by_id(idx('namespace App;\npublic record R(long Id, string Status);'))
    assert a["cs:prop:App.R.Id"].sig != b["cs:prop:App.R.Id"].sig
    assert a["cs:prop:App.R.Status"].attrs["json_name"] == "st"


def test_class_primary_constructor_params_are_not_properties():
    f = idx("namespace App;\npublic class OrderService(IOrderRepo repo) { public int Count() => repo.Count(); }")
    assert not kind(f, "cs_property")


# ── 3. Nested types ──

NESTED = """using System;
using MediatR;
namespace App;
public static class CreateOrder {
    public class Command { public int Id { get; set; } public void Run() { } }
}
public static class DeleteOrder {
    public class Command { public int Id { get; set; } }
    public enum Mode { Soft, Hard }
}
public class Top { }"""


def test_nested_types_get_distinct_ids():
    f = idx(NESTED)
    n = by_id(f)
    a, b = n["cs:type:App.CreateOrder.Command"], n["cs:type:App.DeleteOrder.Command"]
    assert a.name == b.name == "Command"
    assert a.attrs["outer"] == "CreateOrder" and b.attrs["outer"] == "DeleteOrder"
    assert a.attrs["ns"] == "App" and a.attrs["full"] == "App.CreateOrder.Command"
    assert a.attrs["usings"] == ["System", "MediatR"]
    assert "cs:prop:App.CreateOrder.Command.Id" in n and "cs:prop:App.DeleteOrder.Command.Id" in n
    assert "cs:method:App.CreateOrder.Command.Run" in n
    assert n["cs:prop:App.CreateOrder.Command.Id"].attrs["owner"] == "Command"
    e = n["cs:type:App.DeleteOrder.Mode"]
    assert e.kind == "cs_enum" and e.attrs["full"] == "App.DeleteOrder.Mode" and e.attrs["ns"] == "App"
    top = n["cs:type:App.Top"]
    assert top.attrs["full"] == "App.Top" and top.attrs["outer"] == ""


# ── 4. JSON attributes ──

def _prop(src: str, pid: str = "cs:prop:App.Dto.Status"):
    return by_id(idx("namespace App;\npublic class Dto {\n" + src + "\n}"))[pid]


def test_json_ignore_changes_sig_and_sets_attr():
    plain = _prop("public string Status { get; set; }")
    stj = _prop("[JsonIgnore] public string Status { get; set; }")
    nsj = _prop("[Newtonsoft.Json.JsonIgnore]\npublic string Status { get; set; }")
    assert plain.sig != stj.sig and stj.attrs["json_ignore"] is True and nsj.attrs["json_ignore"] is True
    assert not plain.attrs.get("json_ignore")


def test_json_name_non_literal_is_marked_unknown():
    p = _prop("[JsonPropertyName(Consts.StatusName)] public string Status { get; set; }")
    assert p.attrs["json_name_unknown"] is True
    q = _prop("[JsonProperty(Consts.StatusName)] public string Status { get; set; }")
    assert q.attrs["json_name_unknown"] is True
    lit = _prop('[JsonPropertyName("st")] public string Status { get; set; }')
    assert lit.attrs["json_name"] == "st" and not lit.attrs.get("json_name_unknown")


def test_newtonsoft_json_property_names():
    assert _prop('[JsonProperty("st")] public string Status { get; set; }').attrs["json_name"] == "st"
    assert _prop('[JsonProperty(PropertyName = "st")] public string Status { get; set; }').attrs["json_name"] == "st"


# ── 5. Endpoint routes ──

def _endpoints(src: str) -> dict:
    return {n.id: n for n in kind(idx(src, "src/App/Controllers/X.cs"), "api_endpoint")}


def test_http_attribute_name_is_not_a_route():
    eps = _endpoints("""namespace App;
[ApiController]
[Route("api/orders")]
public class OrdersController : ControllerBase {
    [HttpGet(Name = "GetOrders")] public IActionResult List() => Ok();
    [HttpGet(Template = "{id}", Name = "GetOrder")] public IActionResult Get(int id) => Ok();
}""")
    assert set(eps) == {"api:GET /api/orders", "api:GET /api/orders/{}"}


def test_non_literal_route_is_marked_unknown_and_distinct():
    eps = _endpoints("""namespace App;
[ApiController]
[Route("api/orders")]
public class OrdersController : ControllerBase {
    [HttpGet] public IActionResult List() => Ok();
    [HttpGet(Routes.ById)] public IActionResult GetById(int id) => Ok();
}""")
    assert "api:GET /api/orders" in eps
    assert len(eps) == 2
    unknown = next(e for e in eps.values() if e.attrs.get("route_unknown"))
    assert unknown.attrs["action"] == "GetById"
    assert not eps["api:GET /api/orders"].attrs.get("route_unknown")


def test_inherited_route_prefix_from_other_file_is_flagged():
    eps = _endpoints("""namespace App;
public class OrdersController : BaseApiController {
    [HttpGet("{id}")] public IActionResult Get(int id) => Ok();
}""")
    assert len(eps) == 1
    ep = next(iter(eps.values()))
    assert ep.attrs["needs_base_route"] is True and ep.attrs["route_inherited"] is True
    assert ep.attrs["controller"] == "Orders" and ep.attrs["relative_route"] == "{id}"
    assert ep.id != "api:GET /{}"


def test_inherited_route_prefix_resolved_in_same_file():
    eps = _endpoints("""namespace App;
[ApiController]
[Route("api/[controller]")]
public abstract class BaseApiController : ControllerBase { }
public class OrdersController : BaseApiController {
    [HttpGet("{id}")] public IActionResult Get(int id) => Ok();
}""")
    assert "api:GET /api/orders/{}" in eps
    assert eps["api:GET /api/orders/{}"].attrs["route_inherited"] is True
    assert not eps["api:GET /api/orders/{}"].attrs.get("needs_base_route")


def test_minimal_api_in_extension_method_with_groups():
    f = idx("""namespace App;
public static class OrderEndpoints {
    public static void MapOrderEndpoints(this WebApplication app) {
        app.MapGet("/health", () => "ok");
        var g = app.MapGroup("/api/orders").WithTags("Orders");
        g.MapGet("/{id}", (int id) => id);
        var admin = g.MapGroup("admin");
        admin.MapDelete("/{id}", (int id) => id);
        app.MapGroup("/api/v2").MapPost("/items", () => 1);
    }
}""", "src/App/Endpoints/OrderEndpoints.cs")
    ids = {n.id for n in kind(f, "api_endpoint")}
    assert ids == {"api:GET /health", "api:GET /api/orders/{}", "api:DELETE /api/orders/admin/{}", "api:POST /api/v2/items"}


def test_minimal_api_top_level_groups():
    f = idx("""var app = WebApplication.Create();
var orders = app.MapGroup("/api/orders");
orders.MapGet("/", () => 1);
orders.MapPut("/{id}", (int id) => 1);
app.Run();""", "src/App/Program.cs")
    ids = {n.id for n in kind(f, "api_endpoint")}
    assert ids == {"api:GET /api/orders", "api:PUT /api/orders/{}"}


# ── 6. Node lines ──

def test_node_line_is_declaration_line_not_attribute_line():
    f = idx("""namespace App;
[ApiController]
[Route("api/orders")]
public class OrdersController : ControllerBase
{
    [JsonIgnore]
    [Obsolete]
    public string Status { get; set; }

    [HttpGet]
    [ProducesResponseType(200)]
    public IActionResult List()
    {
        return Ok();
    }
}""")
    n = by_id(f)
    assert n["cs:type:App.OrdersController"].line == 4
    assert n["cs:prop:App.OrdersController.Status"].line == 8
    assert n["cs:method:App.OrdersController.List"].line == 12
    assert n["cs:method:App.OrdersController.List"].end_line == 15
    assert n["api:GET /api/orders"].line == 12


# ── 7. Stored-procedure call data ──

def _proc_refs(body: str, extra: str = "") -> dict:
    f = idx("""using System.Data;
namespace App;
public class Repo {
    private readonly IDbConnection _conn;
    """ + extra + """
    public async Task M(int customerId) {
""" + body + """
    }
}""")
    return {r.target: r for r in f.refs if r.kind == "sql_proc"}


def test_proc_ref_anonymous_params_and_result_type():
    refs = _proc_refs("""        var rows = await _conn.QueryAsync<OrderSummary>("dbo.usp_GetOrderSummary",
            new { CustomerId = customerId, Status = "x" }, commandType: CommandType.StoredProcedure);""")
    r = refs["dbo.usp_GetOrderSummary"]
    assert r.data["params"] == ["CustomerId", "Status"]
    assert r.data["result_type"] == "OrderSummary"
    assert "line" in r.data


def test_proc_ref_ado_params():
    refs = _proc_refs("""        using var cmd = new SqlCommand("dbo.usp_Save", conn);
        cmd.CommandType = CommandType.StoredProcedure;
        cmd.Parameters.AddWithValue("@CustomerId", customerId);
        cmd.Parameters.Add(new SqlParameter("@Status", "x"));
        cmd.ExecuteNonQuery();""")
    r = refs["dbo.usp_Save"]
    assert r.data["params"] == ["CustomerId", "Status"]
    assert "result_type" not in r.data


def test_proc_ref_dynamic_parameters_and_unknown():
    refs = _proc_refs("""        var p = new DynamicParameters();
        p.Add("CustomerId", customerId);
        p.Add("@Total", 1);
        await _conn.ExecuteAsync("dbo.usp_Dyn", p, commandType: CommandType.StoredProcedure);
        await _conn.QueryFirstOrDefaultAsync<int>("dbo.usp_NoParams", commandType: CommandType.StoredProcedure);""")
    assert refs["dbo.usp_Dyn"].data["params"] == ["CustomerId", "Total"]
    assert "params" not in refs["dbo.usp_NoParams"].data
    assert refs["dbo.usp_NoParams"].data["result_type"] == "int"


def test_fixture_proc_ref_data():
    from pathlib import Path
    p = Path(__file__).parent / "fixtures/sample/webapi/src/Shop.Api/Services/OrderService.cs"
    f = idx(p.read_text(), "src/Shop.Api/Services/OrderService.cs")
    r = next(r for r in f.refs if r.kind == "sql_proc" and r.target == "dbo.usp_GetOrderSummary")
    assert r.data["params"] == ["CustomerId"] and r.data["result_type"] == "OrderSummary"
