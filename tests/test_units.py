from pr_reviewer.indexers.angular import index_angular, template_expressions
from pr_reviewer.indexers.base import unwrap_type
from pr_reviewer.indexers.csharp import index_csharp, normalize_route
from pr_reviewer.indexers.sql import build_schema, extract_sql_refs, parse_sql_file
from pr_reviewer.linkers import _route_score
from pr_reviewer.platforms import parse_pr_url


def test_unwrap_type():
    assert unwrap_type("Task<ActionResult<List<OrderDto>>>") == ("OrderDto", True)
    assert unwrap_type("Observable<OrderDto[]>") == ("OrderDto", True)
    assert unwrap_type("string?") == ("string", False)


def test_route_normalization_and_matching():
    assert normalize_route("api/Orders/{id:int}") == "/api/orders/{}"
    assert _route_score(["orders", "{}"], ["api", "orders", "{}"]) == 0.8
    assert _route_score(["api", "orders"], ["api", "orders"]) == 1.0
    assert _route_score(["customers"], ["api", "orders"]) == 0.0


def test_angular_http_call_url_resolution():
    src = """
    @Injectable() export class S {
      private base = `${environment.apiUrl}/orders`;
      constructor(private http: HttpClient) {}
      one(id: number) { return this.http.get<OrderDto>(`${this.base}/${id}/lines?x=1`); }
      two() { return this.http.post(environment.apiUrl + '/orders/' + 5, {}); }
    }"""
    facts = index_angular("s.service.ts", src)
    urls = sorted(n.attrs["url"] for n in facts.nodes if n.kind == "http_call")
    assert urls == ["/orders/{}", "/orders/{}/lines"]


def test_template_aliases():
    exprs, aliases = template_expressions(
        '<li *ngFor="let o of orders$ | async">{{ o.status }}</li>'
        '@if (order$ | async; as order) { {{ order.total }} } @for (l of order.lines; track l.id) {}')
    assert aliases["o"] == {"expr": "orders$ | async", "iter": True}
    assert aliases["order"]["expr"] == "order$ | async"
    assert aliases["l"]["iter"] is True


def test_csharp_endpoints_and_ef():
    src = """
    namespace A;
    [ApiController][Route("api/[controller]")]
    public class OrdersController : ControllerBase {
        [HttpGet("{id}")] public ActionResult<OrderDto> Get(int id) => Ok();
    }
    public class Ctx : DbContext {
        public DbSet<Order> Orders { get; set; }
        protected override void OnModelCreating(ModelBuilder b) {
            b.Entity<Order>().Property(e => e.Status).HasColumnName("order_status");
        }
    }"""
    facts = index_csharp("x.cs", src)
    assert any(n.id == "api:GET /api/orders/{}" for n in facts.nodes)
    assert facts.extra["ef"]["dbsets"] == [{"context": "Ctx", "prop": "Orders", "entity": "Order"}]
    assert facts.extra["ef"]["columns"] == [{"entity": "Order", "prop": "Status", "column": "order_status"}]


def test_sql_ops_and_replay():
    ops = parse_sql_file("""
    CREATE TABLE dbo.T (Id INT NOT NULL PRIMARY KEY, Name NVARCHAR(50) NULL)
    GO
    IF NOT EXISTS (SELECT 1 FROM sys.columns WHERE name = 'Code')
    BEGIN
        ALTER TABLE dbo.T ADD Code VARCHAR(10) NOT NULL CONSTRAINT DF_T_Code DEFAULT ('x')
    END
    GO
    ALTER TABLE [dbo].[T] ALTER COLUMN [Name] NVARCHAR(20) NOT NULL
    GO
    EXEC sp_rename 'dbo.T.Code', 'ShortCode', 'COLUMN'
    GO
    CREATE UNIQUE INDEX IX_T_Name ON dbo.T (Name)
    """)
    state = build_schema([("database", "a.sql", ops)])
    cols = state["tables"]["dbo.t"]["columns"]
    assert set(cols) == {"id", "name", "shortcode"}
    assert cols["name"]["nullable"] is False and cols["name"]["type"] == "NVARCHAR(20)"
    assert cols["shortcode"]["default"] is not None
    assert ["name"] in state["tables"]["dbo.t"]["uniques"]


def test_sql_refs_extraction():
    refs = extract_sql_refs("SELECT o.Id, o.Status, Name FROM dbo.Orders o JOIN Customers c ON c.Id = o.CustomerId; "
                            "INSERT INTO dbo.Audit (OrderId) VALUES (1); EXEC dbo.usp_Log")
    assert set(refs["tables"]) == {"dbo.orders", "dbo.customers", "dbo.audit"}
    assert ["o", "status"] in refs["qualified"]
    assert "name" in refs["idents"]
    assert refs["inserts"] == {"dbo.audit": ["orderid"]}
    assert refs["procs"] == ["dbo.usp_log"]


def test_parse_pr_urls():
    gh = parse_pr_url("https://github.com/acme/shop-api/pull/42")
    assert (gh.platform, gh.owner, gh.repo_name, gh.number) == ("github", "acme", "shop-api", 42)
    az = parse_pr_url("https://dev.azure.com/acme/Shop%20Project/_git/Shop.Api/pullrequest/7")
    assert (az.platform, az.project, az.repo_name, az.number) == ("azure", "Shop Project", "Shop.Api", 7)
    vs = parse_pr_url("https://acme.visualstudio.com/Shop/_git/Shop.Web/pullrequest/9")
    assert (vs.org_url, vs.repo_name) == ("https://acme.visualstudio.com", "Shop.Web")


def test_unexpanded_pipeline_variables_are_ignored(monkeypatch):
    from pr_reviewer.config import Settings

    monkeypatch.setenv("PRR_DEV_DB_CONNECTION", "$(PRR_DEV_DB_CONNECTION)")
    monkeypatch.setenv("PRR_OPENAI_MODEL", "my-model")
    s = Settings(_env_file=None)
    assert s.dev_db_connection == "" and s.openai_model == "my-model"


def test_devdb_snapshot_wins_on_structure_but_keeps_repo_location():
    repo_ops = parse_sql_file("CREATE TABLE dbo.T (Id INT NOT NULL, Name NVARCHAR(50) NULL)\nGO\n"
                              "CREATE PROCEDURE dbo.p AS SELECT Id FROM dbo.T\nGO\n")
    devdb_ops = [
        {"op": "create_table", "table": "dbo.t", "name": "dbo.T", "line": 0, "constraints": [], "columns": [
            {"name": "Id", "type": "INT", "nullable": False}, {"name": "Name", "type": "NVARCHAR(80)", "nullable": True},
            {"name": "Extra", "type": "INT", "nullable": True}]},
        {"op": "module", "kind": "view", "name": "dbo.v", "display": "dbo.V", "line": 0,
         "refs": extract_sql_refs("SELECT Name FROM dbo.T"), "body_hash": "x"},
    ]
    state = build_schema([("database", "Tables/T.sql", repo_ops), ("devdb", "__devdb__", devdb_ops)])
    t = state["tables"]["dbo.t"]
    assert t["file"] == "Tables/T.sql"
    assert t["columns"]["name"]["type"] == "NVARCHAR(80)" and t["columns"]["name"]["file"] == "Tables/T.sql"
    assert t["columns"]["extra"]["repo"] == "devdb"
    assert set(state["modules"]) == {"dbo.p", "dbo.v"}


def test_sql_refs_ignore_ctes_derived_aliases_and_builtins():
    refs = extract_sql_refs("""
        WITH cte AS (SELECT Id FROM dbo.Orders), cte2 (x) AS (SELECT 1)
        UPDATE t SET t.Status = 'X' FROM (SELECT * FROM cte) t JOIN dbo.Customers c ON c.Id = t.Id
        SELECT value FROM STRING_SPLIT(@ids, ',')
    """)
    assert set(refs["tables"]) == {"dbo.orders", "dbo.customers"}


def test_sql_alias_reused_for_derived_table_and_real_table_is_ambiguous():
    # `R` is a CROSS APPLY derived table in one statement and the CpRoster table in another: R.CpRosterId must
    # not be attributed to the table (audit case: false "column does not exist").
    refs = extract_sql_refs("""
        INSERT INTO dbo.Hdr (RosterId) SELECT R.CpRosterId FROM Pairs P
        CROSS APPLY (SELECT TOP 1 RO.Id AS CpRosterId FROM dbo.CpRoster RO WHERE RO.EmpId = P.EmpId) R;
        SELECT 1 FROM dbo.Hdr H JOIN dbo.CpRoster R ON R.Id = H.RosterId;
    """)
    assert ["r", "cprosterid"] not in refs["qualified"]
    assert "r" not in refs["aliases"]
    assert ["ro", "empid"] in refs["qualified"]                  # unambiguous aliases still resolve


def test_typescript_array_and_dom_members_are_not_model_reads():
    src = """
    export class Panel {
      tabs: Tab[] = [];
      onScroll(event: Event, items: Tab[], tab: Tab) {
        const a = items.length;
        const b = event.target;
        const c = tab.title;
      }
    }"""
    facts = index_angular("panel.component.ts", src)
    reads = {r.target for r in facts.refs if r.kind in ("tsread", "member")}
    assert "Tab.title" in reads
    assert not any(t.endswith(".length") or t.startswith("Event.") for t in reads)


def test_csharp_indexes_fields_nested_types_and_skips_locals_and_collections():
    src = """
    namespace A;
    public static class Limits { public const int Max = 5; public static class Messages { public const string Bad = "x"; } }
    public class Repo {
        private readonly int _cap = 1;
        public int Run(List<Item> items) {
            int Local(int a) => a + 1;
            items.Add(null);
            var n = items.Count;
            return Local(_cap) + Limits.Max + n;
        }
    }"""
    facts = index_csharp("x.cs", src)
    fields = {n.name for n in facts.nodes if n.kind == "cs_field"}
    assert fields == {"Max", "Bad", "_cap"}
    assert next(n for n in facts.nodes if n.name == "Messages").attrs["outer"] == "Limits"
    members = {r.target for r in facts.refs if r.kind == "member"}
    assert "Limits.Max" in members
    assert not any(m.endswith((".Add", ".Count", ".Local")) for m in members)
