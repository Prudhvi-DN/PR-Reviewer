"""The revamped dependency map: layers, sides, link evidence, covering tests, and the search-as-you-type endpoint."""
from pr_reviewer.analysis.feature_map import feature_dependencies, feature_map, search_features
from pr_reviewer.analysis.layers import LAYER_IDS, layers_used, node_layer, unit_layer
from pr_reviewer.analysis.relations import relations_graph
from pr_reviewer.graph.model import CONTAINS, Edge, KnowledgeGraph, Node


def _g() -> KnowledgeGraph:
    """Screen → client service → endpoint/controller → service (via interface) → repository → proc → table,
    a second screen using the same service, and a spec test of the first screen."""
    g = KnowledgeGraph()
    add = g.add_node
    add(Node("ts:Plan", "ts_class", "PlanComponent", "webapp", "src/plan/plan.component.ts", 4))
    add(Node("ts:Plan.load", "ts_method", "load", "webapp", "src/plan/plan.component.ts", 20))
    add(Node("ts:Board", "ts_class", "BoardComponent", "webapp", "src/board/board.component.ts", 3))
    add(Node("ts:Board.init", "ts_method", "init", "webapp", "src/board/board.component.ts", 9))
    add(Node("ts:PlanSvc", "ts_class", "PlanService", "webapp", "src/plan/plan.service.ts", 6))
    add(Node("ts:PlanSvc.get", "ts_method", "get", "webapp", "src/plan/plan.service.ts", 12))
    add(Node("ts:http", "http_call", "GET /api/plan", "webapp", "src/plan/plan.service.ts", 13))
    add(Node("ep", "api_endpoint", "GET /api/plan", "webapi", "Controllers/PlanController.cs", 15))
    add(Node("cs:PlanC", "cs_type", "PlanController", "webapi", "Controllers/PlanController.cs", 8))
    add(Node("cs:PlanC.Get", "cs_method", "Get", "webapi", "Controllers/PlanController.cs", 15))
    add(Node("cs:IPlanSvc", "cs_type", "IPlanService", "webapi", "Services/IPlanService.cs", 3))
    add(Node("cs:PlanSvc", "cs_type", "PlanService", "webapi", "Services/PlanService.cs", 5))
    add(Node("cs:PlanSvc.Load", "cs_method", "Load", "webapi", "Services/PlanService.cs", 22))
    add(Node("cs:Repo", "cs_type", "PlanRepository", "webapi", "Data/PlanRepository.cs", 7))
    add(Node("cs:Repo.Read", "cs_method", "Read", "webapi", "Data/PlanRepository.cs", 30))
    add(Node("db:proc", "db_proc", "App.GetPlan", "database", "Procs/GetPlan.sql", 1))
    add(Node("db:table", "db_table", "App.Plan", "database", "Tables/Plan.sql", 1))
    add(Node("db:col", "db_column", "Hours", "database", "Tables/Plan.sql", 4))
    add(Node("ts:PlanSpec", "ts_class", "TestHostComponent", "webapp", "src/plan/plan.component.spec.ts", 2))
    for a, b in [("ts:Plan", "ts:Plan.load"), ("ts:Board", "ts:Board.init"), ("ts:PlanSvc", "ts:PlanSvc.get"),
                 ("cs:PlanC", "cs:PlanC.Get"), ("cs:PlanSvc", "cs:PlanSvc.Load"), ("cs:Repo", "cs:Repo.Read"),
                 ("db:table", "db:col")]:
        g.add_edge(Edge(a, b, CONTAINS))
    g.add_edge(Edge("ts:Plan.load", "ts:PlanSvc.get", "calls"))
    g.add_edge(Edge("ts:Board.init", "ts:PlanSvc.get", "calls"))
    g.add_edge(Edge("ts:PlanSvc.get", "ts:http", "calls"))
    g.add_edge(Edge("ts:http", "ep", "fetches", 0.8))                    # URL matched to a route: inferred
    g.add_edge(Edge("ep", "cs:PlanC.Get", "handled_by"))
    g.add_edge(Edge("cs:PlanC.Get", "cs:IPlanSvc", "uses"))
    g.add_edge(Edge("cs:IPlanSvc", "cs:PlanSvc", "dispatches"))
    g.add_edge(Edge("cs:PlanSvc.Load", "cs:Repo.Read", "calls"))
    g.add_edge(Edge("cs:Repo.Read", "db:proc", "uses"))
    g.add_edge(Edge("db:proc", "db:col", "references"))
    g.add_edge(Edge("ts:PlanSpec", "ts:Plan", "uses"))                  # the spec test drives the screen
    return g


def test_node_layer_follows_the_request_path():
    n = lambda kind, repo, file="": Node("x", kind, "X", repo, file)
    assert node_layer(n("ts_method", "webapp", "src/a/a.component.ts")) == "screen"
    assert node_layer(n("ng_template", "webapp", "src/a/a.component.html")) == "screen"
    assert node_layer(n("http_call", "webapp", "src/a/a.component.ts")) == "client"   # a call is client plumbing
    assert node_layer(n("ts_method", "webapp", "src/a/a.service.ts")) == "client"
    assert node_layer(n("api_endpoint", "webapi", "X.cs")) == "api"
    assert node_layer(n("cs_method", "webapi", "Controllers/OrdersController.cs")) == "api"
    assert node_layer(n("cs_method", "webapi", "Services/OrderService.cs")) == "logic"
    assert node_layer(n("db_proc", "database")) == "sql"
    assert node_layer(n("db_column", "database")) == "table"
    assert node_layer(n("db_table", "devdb")) == "table"


def test_unit_layer_and_layer_order():
    assert unit_layer("Screen", "webapp") == "screen"
    assert unit_layer("App service", "webapp") == "client"
    assert unit_layer("API", "webapi") == "api"
    assert unit_layer("Data access", "webapi") == "logic"
    assert unit_layer("Stored procedure", "database") == "sql"
    assert unit_layer("Audit table", "database") == "table"
    assert [x["id"] for x in layers_used(["table", "screen", "api"])] == ["screen", "api", "table"]
    assert LAYER_IDS == ["screen", "client", "api", "logic", "sql", "table"]


def test_developer_map_has_layers_sides_and_risk():
    g = _g()
    m = feature_map(g, ["cs:PlanSvc"], 5, "both", dev=True)
    by = {b["id"]: b for b in m["boxes"]}
    assert by["cs:PlanSvc"]["side"] == "start" and by["cs:PlanSvc"]["layer"] == "logic"
    assert by["ts:Plan"]["side"] == "up" and by["ts:Plan"]["layer"] == "screen"
    assert by["ts:PlanSvc"]["layer"] == "client"
    assert by["cs:PlanC"]["side"] == "up" and by["cs:PlanC"]["layer"] == "api"
    assert by["db:table"]["side"] == "down" and by["db:table"]["layer"] == "table"
    assert [x["id"] for x in m["lanes"]] == [l for l in LAYER_IDS if any(b["layer"] == l for b in m["boxes"])]
    i = m["impact"]
    assert i["up"] == sum(1 for b in m["boxes"] if b["side"] in ("up", "both"))
    assert i["up_by_layer"]["screen"] == 2 and i["risk"] == "medium"


def test_links_carry_evidence_confirmed_inferred_and_bridged():
    g = _g()
    m = feature_map(g, ["cs:PlanSvc"], 5, "both", dev=True)
    links = {(l["source"], l["target"]): l for l in m["links"]}
    # screen → client service: a direct, confirmed call with its source location
    l = links[("ts:Plan", "ts:PlanSvc")]
    assert l["kinds"] == ["calls"] and not l["inferred"] and l["confidence"] == 1.0 and not l["via"]
    assert l["samples"][0] == {"from": "PlanComponent.load", "to": "PlanService.get", "kind": "calls",
                               "file": "src/plan/plan.component.ts", "line": 20}
    # client service → API rests on a URL matched to a route
    l = links[("ts:PlanSvc", "cs:PlanC")]
    assert l["inferred"] and l["confidence"] == 0.8 and "fetches" in l["kinds"]
    # the developer map draws data access and procedures, so service → repository → procedure → table are direct links
    for pair in [("cs:PlanSvc", "cs:Repo"), ("cs:Repo", "db:proc"), ("db:proc", "db:table")]:
        assert pair in links and not links[pair]["via"]
    # the controller uses the service's interface; an interface is the same unit as its implementation to a reader
    l = links[("cs:PlanC", "cs:PlanSvc")]
    assert l["via"] == [] and l["kinds"] == ["uses"] and l["samples"][0]["to"] == "IPlanService"


def test_bridged_link_names_what_it_looks_through():
    g = _g()
    m = feature_map(g, ["ts:Plan"], 5, "both", dev=False)     # product view hides services and procedures
    links = {(l["source"], l["target"]): l for l in m["links"]}
    l = links[("cs:PlanC", "db:table")]
    assert l["via"] == ["PlanService", "PlanRepository", "App.GetPlan"]
    assert l["kinds"] and l["samples"]


def test_tests_are_listed_not_drawn_and_never_found():
    g = _g()
    m = feature_map(g, ["cs:PlanSvc"], 5, "both", dev=True)
    assert "ts:PlanSpec" not in {b["id"] for b in m["boxes"]}
    assert m["tests"] == [{"id": "ts:PlanSpec", "name": "TestHostComponent", "file": "src/plan/plan.component.spec.ts",
                           "line": 2, "covers": ["ts:Plan"]}]
    assert m["tests_total"] == 1
    assert all(n.id != "ts:PlanSpec" for n, _ in search_features(g, "test host", dev=True))
    dep = feature_dependencies(g, ["ts:Board"], 3)
    assert "ts:PlanSpec" not in {f["id"] for f in dep["features"]}


def test_code_graph_nodes_have_layers_and_inferred_edges():
    g = _g()
    r = relations_graph(g, ["ts:PlanSvc.get"], 4, "both")
    layer = {n["id"]: n["layer"] for n in r["nodes"]}
    assert layer["ts:PlanSvc.get"] == "client" and layer["ts:Plan.load"] == "screen" and layer["ep"] == "api"
    e = next(x for x in r["edges"] if x["kind"] == "fetches")
    assert e["inferred"] and e["confidence"] == 0.8
    assert [x["id"] for x in r["layers"]] == [l for l in LAYER_IDS if l in set(layer.values())]


def test_suggest_endpoint(monkeypatch):
    from pr_reviewer.ui import server

    app = server.App.__new__(server.App)
    g = _g()
    monkeypatch.setattr(server.App, "_graph", lambda self: g)
    got = app.suggest("plan", "developer")["items"]
    assert got and got[0]["technical"] in ("PlanComponent", "PlanController", "PlanService")
    assert {"id", "label", "technical", "kind", "layer", "repo", "file", "exact"} <= set(got[0])
    assert all(i["id"] != "ts:PlanSpec" for i in got)
    assert app.suggest("p", "developer") == {"items": []}
    prod = app.suggest("plan", "product")["items"]
    assert all(i["kind"] in ("Screen", "Service", "Data", "Audit data") or i["kind"].endswith("data") for i in prod)
