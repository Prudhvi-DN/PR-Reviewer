"""Regression tests for the SQL indexer / schema overlay / rename pairing / DB rule fixes."""
from types import SimpleNamespace

import pytest

from pr_reviewer.analysis.diff import graph_diff
from pr_reviewer.analysis.impact import Impact
from pr_reviewer.analysis.rules import RuleContext, broken_references, contract_changes
from pr_reviewer.builder import build_graph, load_facts, overlay_facts, sync_baseline
from pr_reviewer.graph.model import CONTAINS, MAPS_FIELD, READS, REFERENCES, Edge, KnowledgeGraph, Node, Ref
from pr_reviewer.indexers.sql import build_schema, extract_sql_refs, parse_sql_file, schema_facts, strip_comments
from conftest import git

ORDERS = "Tables/Orders.sql"
SUMMARY = "Procs/usp_GetOrderSummary.sql"


def _rules(result, rule):
    return [f for f in result.findings if f.rule == rule]


def _titles(result):
    return [(f.rule, f.severity, f.title) for f in result.findings]


def _schema(sql):
    return build_schema([("database", "x.sql", parse_sql_file(sql))])


def _cols(sql, table="dbo.orders"):
    return _schema(sql)["tables"][table]["columns"]


# ── 1. alias capture must stop at keywords ───────────────────────────────────

@pytest.mark.parametrize("join", ["JOIN", "INNER JOIN", "LEFT JOIN", "LEFT OUTER JOIN", "CROSS APPLY"])
def test_join_after_unaliased_table_is_not_swallowed(join):
    on = "" if "APPLY" in join else " ON i.OrderId = Orders.Id"
    r = extract_sql_refs(f"SELECT i.Qty FROM dbo.Orders {join} dbo.Items i{on} WHERE i.Qty > 1")
    assert "dbo.items" in r["tables"], r
    assert r["aliases"].get("i") == "dbo.items", r
    assert ["i", "qty"] in r["qualified"]


def test_alias_not_taken_from_keyword_after_as():
    r = extract_sql_refs("UPDATE dbo.Orders SET Status = 'x' WHERE Id = 1")
    assert r["tables"] == ["dbo.orders"]
    assert "set" not in r["aliases"]


# ── 2. bare identifiers are whole identifiers ────────────────────────────────

def test_bare_identifiers_are_not_truncated():
    sql = ("WITH cte AS (SELECT Id FROM dbo.Orders) "
           "SELECT inserted.Id, Foo FROM cte WITH (NOLOCK) "
           "OUTPUT inserted.Id INTO dbo.Log; "
           "SELECT Foo FROM dbo.Orders WITH (NOLOCK) WHERE dbo.Orders.Id > 0")
    idents = extract_sql_refs(sql)["idents"]
    for junk in ("db", "inserte", "wit", "a", "ct"):
        assert junk not in idents, idents
    assert "foo" in idents


# ── 3. per-column lines + strict rename pairing ──────────────────────────────

def test_each_column_has_its_own_line():
    src = open("tests/fixtures/sample/database/Tables/Orders.sql").read()
    cols = _cols(src)
    assert {n: c["line"] for n, c in cols.items()} == {"id": 3, "customerid": 4, "status": 5, "total": 6,
                                                         "createdat": 7}
    facts = schema_facts(_schema(src))
    assert {n.line for n in facts.nodes if n.kind == "db_column"} == {3, 4, 5, 6, 7}
    alter = parse_sql_file("\n\nALTER TABLE dbo.Orders ADD\n  A INT NULL,\n  B INT NULL\n")
    assert [o["column"]["line"] for o in alter] == [4, 5]


def test_unrelated_column_replacement_is_not_a_rename(ws):
    ws.change("database", {ORDERS: ws.edit("database", ORDERS, "[Status] NVARCHAR(20) NULL,",
                                           "[Region] NVARCHAR(20) NOT NULL,")})
    result = ws.review("database")
    broken = [f for f in _rules(result, "broken-reference") if "Orders.Status" in f.title]
    assert broken and "renamed" not in broken[0].title, _titles(result)
    assert any("Region" in f.title for f in _rules(result, "db-not-null-add")), _titles(result)


def test_in_place_column_rename_is_still_a_rename(ws):
    ws.change("database", {ORDERS: ws.edit("database", ORDERS, "[Status] NVARCHAR(20) NULL,",
                                           "[OrderStatus] NVARCHAR(20) NULL,")})
    result = ws.review("database")
    broken = [f for f in _rules(result, "broken-reference") if "Orders.Status" in f.title]
    assert broken and "renamed" in broken[0].title, _titles(result)


def _graph(*nodes, edges=()):
    g = KnowledgeGraph()
    for n in nodes:
        g.add_node(n)
    for e in edges:
        g.add_edge(e)
    return g


def _type(name="T"):
    return Node(f"cs:type:{name}", "cs_type", name, "webapi", "T.cs", 1)


def _method(name, params, ret, line=10, owner="T"):
    return Node(f"cs:method:{owner}.{name}", "cs_method", name, "webapi", "T.cs", line, line + 3,
                f"{name}{params}{ret}", {"owner": owner, "params": params, "return_type": ret, "body": "b"})


def test_unrelated_method_is_not_paired_as_rename():
    t = _type()
    a = _method("Delete", [{"type": "int", "name": "id"}], "Task<bool>")
    b = _method("Export", [{"type": "string", "name": "path"}], "void", line=11)
    g0 = _graph(t, a, edges=[Edge(t.id, a.id, CONTAINS)])
    g1 = _graph(t, b, edges=[Edge(t.id, b.id, CONTAINS)])
    ch = graph_diff(g0, g1)
    assert ch[a.id].renamed_to is None and ch[b.id].renamed_from is None


def test_same_signature_method_in_place_is_a_rename():
    t = _type()
    a = _method("Delete", [{"type": "int", "name": "id"}], "Task<bool>")
    b = _method("Remove", [{"type": "int", "name": "id"}], "Task<bool>")
    g0 = _graph(t, a, edges=[Edge(t.id, a.id, CONTAINS)])
    g1 = _graph(t, b, edges=[Edge(t.id, b.id, CONTAINS)])
    assert graph_diff(g0, g1)[a.id].renamed_to == b.id


def test_two_candidates_are_ambiguous():
    t = _type()
    a1, a2 = _method("A", [], "void", 10), _method("B", [], "void", 20)
    b1, b2 = _method("C", [], "void", 10), _method("D", [], "void", 20)
    g0 = _graph(t, a1, a2, edges=[Edge(t.id, a1.id, CONTAINS), Edge(t.id, a2.id, CONTAINS)])
    g1 = _graph(t, b1, b2, edges=[Edge(t.id, b1.id, CONTAINS), Edge(t.id, b2.id, CONTAINS)])
    ch = graph_diff(g0, g1)
    assert all(c.renamed_to is None and c.renamed_from is None for c in ch.values())


def test_explicit_rename_requires_same_table():
    sql = ("CREATE TABLE dbo.A (Id INT NOT NULL, Status INT NULL)\nGO\n"
           "CREATE TABLE dbo.B (Id INT NOT NULL, Status INT NULL)\nGO\n")
    g0 = KnowledgeGraph()
    g0.add_facts([schema_facts(_schema(sql))])
    g1 = KnowledgeGraph()
    g1.add_facts([schema_facts(_schema(sql + "EXEC sp_rename 'dbo.B.Status', 'State', 'COLUMN'\nGO\n"))])
    ch = graph_diff(g0, g1)
    assert ch["db:column:dbo.b.status"].renamed_to == "db:column:dbo.b.state"
    assert "db:column:dbo.a.status" not in ch


# ── 4. re-creating a table keeps columns other files add ─────────────────────

def _develop_add(ws, path, content):
    ws.merge_to_develop_remotely("database", {path: content})
    git(ws.repo("database"), "pull", "-q", "origin", "develop")


PRIORITY = "ALTER TABLE dbo.Orders ADD Priority INT NULL\nGO\n"
NOTES = ("[CreatedAt] DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()",
         "[CreatedAt] DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),\n    [Notes] NVARCHAR(100) NULL")


@pytest.mark.parametrize("layout,alter_path", [
    ("path", "Upgrades/V010_add_priority.sql"),
    ("migrations", "Migrations/V002__add_priority.sql"),
    ("ssdt", "Tables/OrdersExtra.sql"),
])
def test_recreated_table_keeps_columns_from_other_files(ws, layout, alter_path):
    ws.settings.sql_layout = layout
    _develop_add(ws, alter_path, PRIORITY)
    ws.change("database", {ORDERS: ws.edit("database", ORDERS, *NOTES)})
    result = ws.review("database")
    assert not any("Priority" in f.title for f in result.findings), _titles(result)
    base = build_graph(load_facts(ws.settings), sql_layout=layout)
    assert "db:column:dbo.orders.priority" in base.graph.nodes
    head = overlay_facts(base, "database", ws.changeset("database").files)
    assert "db:column:dbo.orders.priority" in head.graph.nodes
    assert "db:column:dbo.orders.notes" in head.graph.nodes


def test_recreated_table_drops_column_the_pr_removes(ws):
    ws.settings.sql_layout = "migrations"
    _develop_add(ws, "Migrations/V002__add_priority.sql", PRIORITY)
    ws.change("database", {ORDERS: ws.edit("database", ORDERS, "    [Status] NVARCHAR(20) NULL,\n", "")})
    sync_baseline(ws.settings)
    head = overlay_facts(build_graph(load_facts(ws.settings), sql_layout="migrations"), "database",
                         ws.changeset("database").files)
    assert "db:column:dbo.orders.status" not in head.graph.nodes
    assert "db:column:dbo.orders.priority" in head.graph.nodes


# ── 5. T-SQL parsing gaps ────────────────────────────────────────────────────

BASE = "CREATE TABLE dbo.Orders (Id INT NOT NULL, Status NVARCHAR(20) NULL)\nGO\n"


def test_sp_rename_named_parameters():
    cols = _cols(BASE + "EXEC sp_rename @objname = N'dbo.Orders.Status', @newname = N'OrderStatus', "
                        "@objtype = N'COLUMN'\nGO\n")
    assert "orderstatus" in cols and "status" not in cols


def test_single_line_if_col_length_add():
    cols = _cols(BASE + "IF COL_LENGTH('dbo.Orders','Notes') IS NULL ALTER TABLE dbo.Orders ADD Notes NVARCHAR(100) NULL\n")
    assert "notes" in cols and cols["notes"]["nullable"]


@pytest.mark.parametrize("drop", ["IF OBJECT_ID('dbo.X') IS NOT NULL DROP TABLE dbo.X", "DROP TABLE IF EXISTS dbo.X"])
def test_drop_table_variants(drop):
    s = _schema("CREATE TABLE dbo.X (Id INT)\nGO\n" + drop + "\nGO\n")
    assert "dbo.x" not in s["tables"]


@pytest.mark.parametrize("nn", ["NOT\nNULL", "NOT  NULL", "NOT\t NULL"])
def test_not_null_with_odd_whitespace(nn):
    assert not _cols(f"CREATE TABLE dbo.Orders (Id INT {nn}, B INT NULL)")["id"]["nullable"]


def test_inline_check_does_not_make_column_not_null():
    cols = _cols("CREATE TABLE dbo.Orders (Id INT NOT NULL, C INT NULL CHECK (C IS NOT NULL OR Id > 0))")
    assert cols["c"]["nullable"]


def test_comment_markers_inside_strings():
    sql = ("CREATE TABLE dbo.Orders (\n  Id INT NOT NULL,\n  Code NVARCHAR(10) NULL DEFAULT ('--x'),\n"
           "  Tag NVARCHAR(10) NULL DEFAULT ('/* */'),\n  Late INT NOT NULL -- real comment\n) /* c */\nGO\n")
    assert "'--x'" in strip_comments(sql) and "'/* */'" in strip_comments(sql)
    assert "real comment" not in strip_comments(sql)
    cols = _cols(sql)
    assert set(cols) == {"id", "code", "tag", "late"}
    assert cols["late"]["line"] == 5


def test_keyword_named_columns_do_not_split_create_table():
    sql = "CREATE TABLE dbo.Orders\n(\n    Id INT NOT NULL,\n    Begin DATETIME NULL,\n    Update INT NULL,\n" \
          "    Delete BIT NULL,\n    Set INT NULL,\n    End DATETIME NULL\n)\nGO\n"
    assert set(_cols(sql)) == {"id", "begin", "update", "delete", "set", "end"}


def test_drop_constraint_is_not_a_column_drop():
    ops = parse_sql_file("ALTER TABLE dbo.Orders DROP CONSTRAINT DF_Orders_Status\n")
    assert not any(o["op"] == "drop_column" for o in ops)
    assert "status" in _cols(BASE + "ALTER TABLE dbo.Orders DROP CONSTRAINT DF_Orders_Status\nGO\n")


def test_alter_column_with_extra_spaces():
    cols = _cols(BASE + "ALTER TABLE dbo.Orders ALTER  COLUMN  Status NVARCHAR(50) NOT NULL\nGO\n")
    assert cols["status"]["type"] == "NVARCHAR(50)" and not cols["status"]["nullable"]


TVP = "CREATE TYPE dbo.OrderLine AS TABLE\n(\n    ProductId INT NOT NULL,\n    Qty INT NOT NULL\n)\nGO\n"
TVP_PROC = ("CREATE PROCEDURE dbo.usp_SaveLines\n    @Lines dbo.OrderLine READONLY\nAS\nBEGIN\n"
            "    SELECT ProductId, Qty FROM @Lines;\nEND\nGO\n")


def test_table_type_is_indexed_and_referenced_by_procs():
    g = KnowledgeGraph()
    g.add_facts([schema_facts(_schema(TVP + TVP_PROC))])
    assert g.nodes["db:type:dbo.orderline"].kind == "db_type"
    assert {c.name for c in g.children("db:type:dbo.orderline")} == {"dbo.OrderLine.ProductId", "dbo.OrderLine.Qty"}
    assert any(e.src == "db:object:dbo.usp_savelines" for e in g.in_edges("db:type:dbo.orderline", REFERENCES))


def test_table_type_column_change_is_visible_with_callers():
    def graph(tvp):
        g = KnowledgeGraph()
        g.add_facts([schema_facts(_schema(tvp + TVP_PROC))])
        caller = Node("cs:method:Repo.Save", "cs_method", "Save", "webapi", "Repo.cs", 5, 9, "s", {"owner": "Repo"})
        g.add_node(caller)
        g.record(Ref(caller.id, "sql_proc", "dbo.usp_SaveLines"), "db:object:dbo.usp_savelines", 1.0, REFERENCES)
        return g
    g0, g1 = graph(TVP), graph(TVP.replace("Qty INT", "Quantity INT"))
    found = list(contract_changes(_ctx(g0, g1)))
    f = next(f for f in found if "OrderLine" in f.title)
    assert {e.name for e in f.evidence} >= {"dbo.usp_SaveLines", "Repo.Save"}


# ── 6. stored procedure contract ─────────────────────────────────────────────

def test_proc_params_and_outputs_are_parsed():
    src = open("tests/fixtures/sample/database/Procs/usp_GetOrderSummary.sql").read()
    op = next(o for o in parse_sql_file(src) if o["op"] == "module")
    assert [p["name"] for p in op["params"]] == ["customerid"]
    assert op["params"][0]["type"] == "INT" and op["params"][0]["default"] is None
    assert op["outputs"] == ["id", "status", "customername"]
    op2 = next(o for o in parse_sql_file(
        "CREATE PROC dbo.p @a INT = 0, @b NVARCHAR(10) OUTPUT AS\nBEGIN\n"
        "  DECLARE @x INT; SELECT @x = COUNT(*) FROM dbo.T;\n  SELECT * INTO #tmp FROM dbo.T;\n"
        "  SELECT t.A, t.B AS Bee, Cee = t.C, COUNT(*) AS N FROM dbo.T t\n  UNION ALL SELECT 1, 2, 3, 4\nEND\n")
        if o["op"] == "module")
    assert [(p["name"], p["default"]) for p in op2["params"]] == [("a", "0"), ("b", None)]
    assert op2["outputs"] == ["a", "bee", "cee", "n"]


def _callers_data(result_or_graph):
    return [r.ref.data for r in result_or_graph.resolutions.values()
            if r.ref.kind == "sql_proc" and r.dst == "db:object:dbo.usp_getordersummary"]


def test_proc_parameter_rename_breaks_csharp_caller(ws):
    ws.change("database", {SUMMARY: ws.edit("database", SUMMARY, "@CustomerId", "@CustId").replace(
        "= @CustomerId", "= @CustId")})
    result = ws.review("database")
    f = next((f for f in _rules(result, "db-proc-params-change")), None)
    assert f is not None, _titles(result)
    g = build_graph(load_facts(ws.settings)).graph
    assert any("params" in d for d in _callers_data(g))       # C# indexer supplies the passed parameter names
    assert f.severity == "high"
    assert any(e.name == "OrderService.GetSummaryAsync" for e in f.evidence)


def test_proc_output_rename_breaks_result_mapping(ws):
    ws.change("database", {SUMMARY: ws.edit("database", SUMMARY, "c.Name AS CustomerName", "c.Name AS Customer")})
    result = ws.review("database")
    f = next((f for f in _rules(result, "db-proc-result-change")), None)
    assert f is not None, _titles(result)
    g = build_graph(load_facts(ws.settings)).graph
    assert any(d.get("result_type") for d in _callers_data(g))
    assert f.severity == "high"
    assert "customername" in f.message.lower()


def test_proc_body_only_change_stays_low(ws):
    ws.change("database", {SUMMARY: ws.edit("database", SUMMARY, "SET NOCOUNT ON;", "SET NOCOUNT ON; SET XACT_ABORT ON;")})
    result = ws.review("database")
    assert [f.severity for f in _rules(result, "db-object-change")] == ["low"], _titles(result)
    assert not _rules(result, "db-proc-params-change") and not _rules(result, "db-proc-result-change")


def _ctx(g0, g1):
    changes = graph_diff(g0, g1)
    cs = SimpleNamespace(role="database", paths=set(), files=[], file=lambda p: None)
    return RuleContext(g0, g1, changes, Impact({}, []), cs)


def _proc_graphs(old_proc, new_proc, data):
    def graph(proc_sql):
        g = KnowledgeGraph()
        g.add_facts([schema_facts(_schema(proc_sql))])
        t = Node("cs:type:Models.OrderSummary", "cs_type", "OrderSummary", "webapi", "M.cs", 1)
        p = Node("cs:property:Models.OrderSummary.CustomerName", "cs_property", "CustomerName", "webapi", "M.cs", 3,
                 3, "x", {"owner": "OrderSummary", "type": "string"})
        caller = Node("cs:method:Svc.Get", "cs_method", "Get", "webapi", "S.cs", 5, 9, "s", {"owner": "Svc"})
        for n in (t, p, caller):
            g.add_node(n)
        g.add_edge(Edge(t.id, p.id, CONTAINS))
        g.record(Ref(caller.id, "sql_proc", "dbo.usp_x", dict(data)), "db:object:dbo.usp_x", 1.0, REFERENCES)
        return g
    return graph(old_proc), graph(new_proc)


PROC = "CREATE PROCEDURE dbo.usp_x @CustomerId INT AS\nBEGIN\n  SELECT c.Name AS CustomerName FROM dbo.C c WHERE c.Id = @CustomerId\nEND\n"


def test_proc_param_change_is_high_when_caller_params_known():
    g0, g1 = _proc_graphs(PROC, PROC.replace("@CustomerId", "@CustId"), {"params": ["CustomerId"]})
    f = next(f for f in contract_changes(_ctx(g0, g1)) if f.rule == "db-proc-params-change")
    assert f.severity == "high" and f.category == "breaking-change"
    assert "Svc.Get" in {e.name for e in f.evidence}


def test_proc_new_param_with_default_is_not_breaking():
    g0, g1 = _proc_graphs(PROC, PROC.replace("@CustomerId INT", "@CustomerId INT, @Top INT = 10"),
                          {"params": ["CustomerId"]})
    rules = [f.rule for f in contract_changes(_ctx(g0, g1))]
    assert "db-proc-params-change" not in rules and "db-object-change" in rules


def test_proc_output_change_is_high_when_result_type_known():
    g0, g1 = _proc_graphs(PROC, PROC.replace("AS CustomerName", "AS Customer"), {"result_type": "OrderSummary"})
    f = next(f for f in contract_changes(_ctx(g0, g1)) if f.rule == "db-proc-result-change")
    assert f.severity == "high"


# ── 7. widening a column type is not a risk ──────────────────────────────────

MIG = "Migrations/V002__widen.sql"


@pytest.mark.parametrize("stmt", [
    "ALTER TABLE dbo.Orders ALTER COLUMN Status NVARCHAR(50) NULL",
    "ALTER TABLE dbo.Orders ALTER COLUMN Total DECIMAL(20,2) NOT NULL",
])
def test_widening_type_change_is_info(ws, stmt):
    ws.change("database", {MIG: stmt + "\nGO\n"})
    result = ws.review("database")
    sev = [f.severity for f in _rules(result, "db-type-change")]
    assert sev in ([], ["info"]), _titles(result)


def test_widening_past_ef_property_type_is_still_reported(ws):
    ws.change("database", {MIG: "ALTER TABLE dbo.Orders ALTER COLUMN CustomerId BIGINT NOT NULL\nGO\n"})
    result = ws.review("database")
    assert [f.severity for f in _rules(result, "db-type-change")] == ["medium"], _titles(result)


def test_narrowing_is_still_high(ws):
    ws.change("database", {MIG: "ALTER TABLE dbo.Orders ALTER COLUMN Status NVARCHAR(10) NULL\nGO\n"})
    result = ws.review("database")
    assert [f.severity for f in _rules(result, "db-type-change")] == ["high"], _titles(result)


# ── 8. [JsonIgnore] / uncertain wire names ───────────────────────────────────

def _dto_graphs(new_attrs, old_attrs=None, remove=False):
    def graph(attrs, with_prop=True):
        t = Node("cs:type:Models.OrderDto", "cs_type", "OrderDto", "webapi", "D.cs", 1)
        p = Node("cs:property:Models.OrderDto.Status", "cs_property", "Status", "webapi", "D.cs", 4, 4,
                 "sig" + repr(sorted(attrs.items())), {"owner": "OrderDto", "type": "string", "core_type": "string", **attrs})
        tp = Node("ts:prop:Order.status", "ts_prop", "status", "webapp", "order.ts", 3, 3, "t",
                  {"owner": "Order", "type": "string"})
        tpl = Node("ng:template:list", "ng_template", "list", "webapp", "list.html", 1, 9, "h", {})
        g = _graph(t, tp, tpl, edges=[Edge(tpl.id, tp.id, READS)])
        ref = Ref(tp.id, "api_field", "OrderDto.status")
        if with_prop:
            g.add_node(p)
            g.add_edge(Edge(t.id, p.id, CONTAINS))
            g.record(ref, p.id, 1.0, MAPS_FIELD)
        else:
            g.record(ref, None)
        return g
    return graph(old_attrs or {}), graph(new_attrs, not remove)


def test_json_ignore_added_is_a_contract_removal():
    g0, g1 = _dto_graphs({"json_ignore": True})
    f = next(f for f in contract_changes(_ctx(g0, g1)) if "OrderDto.Status" in f.title)
    assert f.severity == "critical"
    assert any(e.repo == "webapp" for e in f.evidence)


def test_json_ignore_with_unknown_wire_name_is_downgraded():
    g0, g1 = _dto_graphs({"json_ignore": True, "json_name_unknown": True}, {"json_name_unknown": True})
    f = next(f for f in contract_changes(_ctx(g0, g1)) if "OrderDto.Status" in f.title)
    assert f.severity == "high"


def test_removed_property_with_unknown_wire_name_is_downgraded():
    g0, g1 = _dto_graphs({}, {"json_name_unknown": True}, remove=True)
    f = next(f for f in broken_references(_ctx(g0, g1)) if "OrderDto.Status" in f.title)
    assert f.severity == "high"
    g0, g1 = _dto_graphs({}, {}, remove=True)
    assert next(broken_references(_ctx(g0, g1))).severity == "critical"


# ── A–D. aliases scoped per statement; local relations never become tables ──

def _pairs(refs):
    return {(refs["aliases"].get(a), c) for a, c in refs["qualified"]}


@pytest.mark.parametrize("sql,tables", [
    ("UPDATE FD SET FD.ValidationErrors = 'x' FROM #FileData FD WHERE FD.Id = 1", set()),
    ("UPDATE T SET T.[X] = S.[X] FROM [App].[CpPlanDlvWeek] T INNER JOIN @Weeks S ON S.Id = T.Id",
     {"app.cpplandlvweek"}),
    ("DELETE d FROM App.X d JOIN App.Y y ON y.Id = d.YId", {"app.x", "app.y"}),
    ("MERGE dbo.T AS T USING @Src AS S ON T.Id = S.Id WHEN MATCHED THEN UPDATE SET T.A = S.A "
     "WHEN NOT MATCHED THEN INSERT (Id, A) VALUES (S.Id, S.A);", {"dbo.t"}),
])
def test_update_delete_merge_target_alias_is_not_a_table(sql, tables):
    refs = extract_sql_refs(sql)
    assert set(refs["tables"]) == tables, refs
    assert all(k in tables for k, _ in _pairs(refs)), refs


def test_update_alias_target_columns_resolve_to_the_aliased_table():
    refs = extract_sql_refs("UPDATE T SET T.[X] = S.[X] FROM [App].[CpPlanDlvWeek] T INNER JOIN @Weeks S ON S.Id = T.Id")
    assert ("app.cpplandlvweek", "x") in _pairs(refs)


def test_alias_scope_is_per_statement():
    refs = extract_sql_refs("""
        SELECT M.Grp FROM dbo.A a
        INNER JOIN [App].[Maps] M ON M.Id = a.MapId
        CREATE TABLE #Map ([Grp] INT, [Metric] INT, [IsSum] BIT)
        INSERT INTO #Map (Grp, Metric, IsSum) SELECT 1, 2, 0
        SELECT M.[Metric], M.[IsSum] FROM #Map M
    """)
    pairs = _pairs(refs)
    assert ("app.maps", "grp") in pairs and ("app.maps", "id") in pairs
    assert ("app.maps", "metric") not in pairs and ("app.maps", "issum") not in pairs
    assert "dbo.#map" not in refs["tables"] and "dbo.map" not in refs["tables"]


@pytest.mark.parametrize("local", [
    "CREATE TABLE #CapPlan (CapabilityId INT, CpPlanId INT)\nSELECT CP.CapabilityId, CP.CpPlanId FROM #CapPlan CP",
    "DECLARE @CapPlan TABLE (CapabilityId INT)\nSELECT CP.CapabilityId FROM @CapPlan CP",
    "WITH CP AS (SELECT 1 AS CapabilityId) SELECT CP.CapabilityId FROM CP",
    "SELECT CP.CapabilityId FROM (SELECT 1 AS CapabilityId) CP",
    "SELECT CP.CapabilityId FROM OPENJSON(@j) WITH (CapabilityId INT) CP",
])
def test_temp_tables_variables_ctes_and_derived_are_local(local):
    refs = extract_sql_refs("SELECT CP.Name FROM App.CpPlan CP WHERE CP.Id = 1;\n" + local)
    pairs = _pairs(refs)
    assert ("app.cpplan", "name") in pairs
    assert not any(c in ("capabilityid", "cpplanid") for _, c in pairs), refs
    assert set(refs["tables"]) == {"app.cpplan"}, refs


def test_cursor_is_not_a_table():
    refs = extract_sql_refs("""
        DECLARE SyncCursor CURSOR LOCAL FAST_FORWARD FOR SELECT Id FROM dbo.T;
        OPEN SyncCursor; FETCH NEXT FROM SyncCursor INTO @x;
        WHILE @@FETCH_STATUS = 0 BEGIN FETCH NEXT FROM SyncCursor INTO @x END
        CLOSE SyncCursor; DEALLOCATE SyncCursor;
    """)
    assert refs["tables"] == ["dbo.t"], refs


def test_temp_table_ddl_does_not_enter_the_schema():
    s = _schema("CREATE TABLE #Work (Id INT)\nGO\nDROP TABLE #Work\nGO\n" + BASE)
    assert set(s["tables"]) == {"dbo.orders"}


# ── E. anchors never land on comments or line 0 ──────────────────────────────

def test_removed_column_anchor_skips_comment_lines(ws):
    text = ws.edit("database", ORDERS, "    [Status] NVARCHAR(20) NULL,\n", "")
    ws.change("database", {ORDERS: "-- Orders: Status column was removed\n" + text})
    result = ws.review("database")
    f = next(f for f in _rules(result, "broken-reference") if "Orders.Status" in f.title)
    assert f.file == ORDERS and f.line > 1, (f.file, f.line)


def test_removed_column_anchor_is_never_line_zero(ws):
    ws.change("database", {ORDERS: ws.edit("database", ORDERS, "    [Status] NVARCHAR(20) NULL,\n", "")})
    result = ws.review("database")
    f = next(f for f in _rules(result, "broken-reference") if "Orders.Status" in f.title)
    assert f.file == ORDERS and f.line > 0, (f.file, f.line)


def test_proc_param_change_without_caller_params_is_medium():
    g0, g1 = _proc_graphs(PROC, PROC.replace("@CustomerId", "@CustId"), {})
    f = next(f for f in contract_changes(_ctx(g0, g1)) if f.rule == "db-proc-params-change")
    assert f.severity == "medium" and "verify" in f.title


def test_ssdt_idempotent_release_script_and_proc_options():
    ops = parse_sql_file(
        "IF NOT EXISTS (SELECT 1 FROM sys.columns WHERE Name = N'Notes' AND Object_ID = Object_ID(N'dbo.Orders'))\n"
        "BEGIN\n    ALTER TABLE [dbo].[Orders] ADD [Notes] NVARCHAR(100) NULL;\nEND\nGO\n"
        "CREATE PROCEDURE [App].[usp_Y]\n    @Id INT,\n    @Lines [App].[LineType] READONLY\nWITH EXECUTE AS OWNER\nAS\n"
        "BEGIN\n  SELECT CASE WHEN x.A = 1 THEN 'y' END AS Flag, x.[B] FROM App.X x WHERE x.Id = @Id\nEND\nGO\n")
    add = next(o for o in ops if o["op"] == "add_column")
    assert add["column"]["name"] == "Notes" and add["column"]["line"] == 3
    mod = next(o for o in ops if o["op"] == "module")
    assert [p["name"] for p in mod["params"]] == ["id", "lines"] and mod["params"][1]["readonly"]
    assert mod["types"] == ["app.linetype", "dbo.int"] or "app.linetype" in mod["types"]
    assert mod["outputs"] == ["flag", "b"]


def test_new_required_param_breaks_an_unchanged_caller_even_when_its_arguments_are_unknown():
    # EXEC via FromSqlRaw: the arguments can't be read, but a caller unchanged since the baseline can't pass a parameter
    # that did not exist then, so a new required parameter is a certain break.
    g0, g1 = _proc_graphs(PROC, PROC.replace("@CustomerId INT", "@CustomerId INT, @PageSize INT"), {})
    f = next(f for f in contract_changes(_ctx(g0, g1)) if f.rule == "db-proc-params-change")
    assert f.severity == "high" and "break" in f.title and "@pagesize" in f.message.lower()


def test_new_required_param_with_a_changed_caller_and_unknown_arguments_is_only_verify():
    g0, g1 = _proc_graphs(PROC, PROC.replace("@CustomerId INT", "@CustomerId INT, @PageSize INT"), {})
    g1.nodes["cs:method:Svc.Get"].attrs["body"] = "changed"   # e.g. a related Web API PR now passes @PageSize
    f = next(f for f in contract_changes(_ctx(g0, g1)) if f.rule == "db-proc-params-change")
    assert f.severity == "medium" and "verify" in f.title
