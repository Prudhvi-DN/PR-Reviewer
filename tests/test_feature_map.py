from pr_reviewer.analysis.feature_map import feature_map, humanize, kind_label, search_features
from pr_reviewer.graph.model import CONTAINS, Edge, KnowledgeGraph, Node


def _g() -> KnowledgeGraph:
    """Screen → http call → endpoint → controller → service (via its interface) → proc → table, plus a shared widget."""
    g = KnowledgeGraph()
    add = g.add_node
    add(Node("ts:class:Capacity", "ts_class", "CapacityPlannerComponent", "webapp", "src/capacity.component.ts"))
    add(Node("ts:m:load", "ts_method", "load", "webapp", "src/capacity.component.ts"))
    add(Node("ts:http:get", "http_call", "GET /api/capacity", "webapp", "src/capacity.service.ts"))
    add(Node("ts:class:CapSvc", "ts_class", "CapacityService", "webapp", "src/capacity.service.ts"))
    add(Node("ep", "api_endpoint", "GET /api/capacity", "webapi", "Controllers/CapacityController.cs"))
    add(Node("cs:CapC", "cs_type", "CapacityController", "webapi", "Controllers/CapacityController.cs"))
    add(Node("cs:CapC.Get", "cs_method", "Get", "webapi", "Controllers/CapacityController.cs"))
    add(Node("cs:ICapRepo", "cs_type", "ICapacityRepository", "webapi", "Repo/ICapacityRepository.cs"))
    add(Node("cs:CapRepo", "cs_type", "CapacityRepository", "webapi", "Repo/CapacityRepository.cs"))
    add(Node("cs:CapRepo.Load", "cs_method", "Load", "webapi", "Repo/CapacityRepository.cs"))
    add(Node("cs:Dto", "cs_type", "CapacityDto", "webapi", "Models/CapacityDto.cs"))
    add(Node("db:proc", "db_proc", "App.CalculateCapacity", "database", "Stored Procedures/CalculateCapacity.sql"))
    add(Node("db:table", "db_table", "App.CapacityPlan", "database", "Tables/CapacityPlan.sql"))
    add(Node("ts:class:Widget", "ts_class", "DataTableComponent", "webapp", "src/table.component.ts"))
    for a, b in [("ts:class:Capacity", "ts:m:load"), ("cs:CapC", "cs:CapC.Get"), ("cs:CapRepo", "cs:CapRepo.Load")]:
        g.add_edge(Edge(a, b, CONTAINS))
    g.add_edge(Edge("ts:m:load", "ts:http:get", "calls"))
    g.add_edge(Edge("ts:http:get", "ep", "fetches"))
    g.add_edge(Edge("ep", "cs:CapC.Get", "handled_by"))
    g.add_edge(Edge("cs:CapC.Get", "cs:ICapRepo", "uses"))      # the controller depends on the interface
    g.add_edge(Edge("cs:ICapRepo", "cs:CapRepo", "dispatches"))
    g.add_edge(Edge("cs:CapC.Get", "cs:Dto", "returns"))
    g.add_edge(Edge("cs:CapRepo.Load", "db:proc", "uses"))
    g.add_edge(Edge("db:proc", "db:table", "references"))
    g.add_edge(Edge("ts:m:load", "ts:class:Widget", "uses"))
    # the widget is used by many other screens: shared plumbing
    for i in range(30):
        add(Node(f"ts:class:Other{i}", "ts_class", f"Other{i}Component", "webapp", f"src/o{i}.component.ts"))
        g.add_edge(Edge(f"ts:class:Other{i}", "ts:class:Widget", "uses"))
    return g


def test_humanize():
    assert humanize("CapacityPlannerComponent") == "Capacity planner"
    assert humanize("ScenarioController") == "Scenario"
    assert humanize("App.CpPlanRollupDays") == "Cp plan rollup days"
    assert humanize("usp_GetOrders") == "Get orders"
    assert humanize("AHTFile") == "AHT file"


def test_kind_label_names_the_schema_when_it_is_not_the_main_one():
    g = _g()
    assert kind_label(g.nodes["db:table"]) == "Table"
    audit = Node("a", "db_table", "Audit.CapacityPlan", "database")
    assert kind_label(audit) == "Audit table"


def test_search_ranks_the_boxes_own_name_above_an_endpoint_match():
    g = _g()
    hits = {n.id: score for n, score in search_features(g, "capacity")}
    assert hits["ts:class:Capacity"] < 2 and hits["cs:CapC"] < 2
    assert hits.get("cs:CapC") is not None  # the endpoint's match is reported as its controller


def test_map_shows_only_screens_services_and_data():
    m = feature_map(_g(), ["db:table"], depth=5, direction="up")
    by_id = {b["id"]: b for b in m["boxes"]}
    assert set(by_id) == {"db:table", "cs:CapC", "ts:class:Capacity"}
    assert by_id["ts:class:Capacity"]["lane"] == "screens" and by_id["ts:class:Capacity"]["kind"] == "Screen"
    assert by_id["cs:CapC"]["lane"] == "services" and by_id["cs:CapC"]["kind"] == "Service"
    assert by_id["db:table"]["lane"] == "data" and by_id["db:table"]["kind"] == "Data" and by_id["db:table"]["start"]
    # the procedure, the repository, its interface, the DTO, methods, calls and endpoints are not boxes
    assert not {"db:proc", "cs:CapRepo", "cs:ICapRepo", "cs:Dto", "ts:m:load", "ts:http:get", "ep"} & set(by_id)


def test_hidden_items_are_looked_through_so_the_links_stay_true():
    m = feature_map(_g(), ["db:table"], depth=5, direction="up")
    pairs = {(l["source"], l["target"]) for l in m["links"]}
    assert ("cs:CapC", "db:table") in pairs               # API → interface → repository → procedure → table
    assert ("ts:class:Capacity", "cs:CapC") in pairs      # screen → call → endpoint → API


def test_a_procedure_is_never_offered_as_a_search_result():
    ids = {n.id for n, _ in search_features(_g(), "capacity")}
    assert "db:proc" not in ids and "cs:CapRepo" not in ids
    assert {"ts:class:Capacity", "cs:CapC", "db:table"} <= ids


def test_shared_widget_used_by_many_is_not_part_of_the_feature():
    m = feature_map(_g(), ["ts:class:Capacity"], depth=5, direction="down")
    assert "ts:class:Widget" not in {b["id"] for b in m["boxes"]}


def test_endpoints_are_the_parts_of_an_api_box():
    m = feature_map(_g(), ["cs:CapC"], depth=1, direction="down")
    api = next(b for b in m["boxes"] if b["id"] == "cs:CapC")
    assert api["parts"] == ["GET /api/capacity"]


def test_developer_view_also_draws_procedures_repositories_and_code_names():
    m = feature_map(_g(), ["db:table"], depth=5, direction="up", dev=True)
    by_id = {b["id"]: b for b in m["boxes"]}
    assert {"db:proc", "cs:CapRepo", "cs:CapC", "ts:class:Capacity"} <= set(by_id)
    assert by_id["db:proc"]["kind"] == "Stored procedure" and by_id["db:proc"]["label"] == "App.CalculateCapacity"
    assert by_id["cs:CapC"]["kind"] == "API" and by_id["cs:CapC"]["label"] == "CapacityController"
    assert "cs:Dto" not in by_id and "cs:ICapRepo" not in by_id   # data shapes and interfaces stay out
    pairs = {(l["source"], l["target"]) for l in m["links"]}
    assert ("cs:CapRepo", "db:proc") in pairs and ("db:proc", "db:table") in pairs


def test_developer_search_offers_procedures():
    assert "db:proc" in {n.id for n, _ in search_features(_g(), "calculate", dev=True)}
    assert "db:proc" not in {n.id for n, _ in search_features(_g(), "calculate")}


def test_search_finds_a_feature_by_its_product_name():
    g = _g()
    assert not search_features(g, "workload forecast")
    hits = {n.id: sc for n, sc in search_features(g, "workload forecast", aliases={"cs:CapC": "Workload forecast"})}
    assert hits == {"cs:CapC": 0}
    # a part of a word in the product name is a match, but not an exact one
    assert {n.id: sc for n, sc in search_features(g, "workl", aliases={"cs:CapC": "Workload forecast"})} == {"cs:CapC": 1}


def test_search_tolerates_typos_only_when_a_word_matches_nothing():
    g = _g()
    exact = {n.id for n, _ in search_features(g, "capacity")}
    typo = {n.id: sc for n, sc in search_features(g, "capcaity")}     # swapped letters
    assert exact and set(typo) == exact and all(sc >= 1 for sc in typo.values())
    assert {n.id for n, _ in search_features(g, "capacty")} == exact   # a missing letter
    assert {n.id for n, _ in search_features(g, "capac")} == exact     # still typing
    assert not search_features(g, "cpa")                               # short words are never guessed
    assert not search_features(g, "zebra")


def test_typo_distance():
    from pr_reviewer.analysis.feature_map import typo_distance
    assert typo_distance("mutli", "multi", 1) == 1
    assert typo_distance("plan", "plan", 1) == 0
    assert typo_distance("planning", "plan", 2) == 3
