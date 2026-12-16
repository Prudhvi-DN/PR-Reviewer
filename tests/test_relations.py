from pr_reviewer.analysis.relations import relations_graph
from pr_reviewer.graph.model import CONTAINS, FETCHES, HANDLED_BY, MAPS_TO, USES, Edge, KnowledgeGraph, Node


def _graph():
    g = KnowledgeGraph()
    for nid, kind, repo, name in [
        ("ts:call", "http_call", "webapp", "POST /notes"),
        ("api:ep", "api_endpoint", "webapi", "POST /api/notes"),
        ("cs:save", "cs_method", "webapi", "Save"),
        ("cs:ctl", "cs_type", "webapi", "NotesController"),
        ("cs:prop", "cs_property", "webapi", "Text"),
        ("db:tbl", "db_table", "database", "App.Note"),
        ("db:col", "db_column", "database", "App.Note.Text"),
        ("db:other", "db_column", "database", "App.Note.Id"),
        ("db:proc", "db_proc", "database", "App.GetNotes"),
    ]:
        g.add_node(Node(nid, kind, name, repo))
    for s, d, k in [("ts:call", "api:ep", FETCHES), ("api:ep", "cs:save", HANDLED_BY), ("cs:save", "cs:prop", USES),
                    ("cs:prop", "db:col", MAPS_TO), ("db:proc", "db:col", "references"),
                    ("db:tbl", "db:col", CONTAINS), ("db:tbl", "db:other", CONTAINS), ("cs:ctl", "cs:save", CONTAINS)]:
        g.add_edge(Edge(s, d, k))
    return g


def _ids(r):
    return {n["id"] for n in r["nodes"]}


def test_used_by_follows_edges_backwards_across_layers():
    r = relations_graph(_graph(), ["db:col"], depth=4, direction="up")
    assert _ids(r) == {"db:col", "cs:prop", "cs:save", "api:ep", "ts:call", "db:proc"}
    assert {(e["source"], e["target"]) for e in r["edges"]} >= {("ts:call", "api:ep"), ("cs:prop", "db:col")}


def test_uses_follows_edges_forwards():
    r = relations_graph(_graph(), ["api:ep"], depth=3, direction="down")
    assert _ids(r) == {"api:ep", "cs:save", "cs:prop", "db:col"}
    assert all(n["side"] in ("start", "down") for n in r["nodes"])


def test_both_ways_and_depth_limit():
    r = relations_graph(_graph(), ["cs:save"], depth=1, direction="both")
    assert _ids(r) == {"cs:save", "api:ep", "cs:prop"}
    sides = {n["id"]: n["side"] for n in r["nodes"]}
    assert sides["api:ep"] == "up" and sides["cs:prop"] == "down"


def test_table_search_brings_in_its_columns_but_not_their_siblings_via_contains():
    r = relations_graph(_graph(), ["db:tbl"], depth=2, direction="up")
    assert {"db:col", "db:other", "cs:prop", "db:proc"} <= _ids(r)
    assert ("db:tbl", "db:col", CONTAINS) in {(e["source"], e["target"], e["kind"]) for e in r["edges"]}


def test_member_label_includes_owner_and_node_cap_truncates():
    r = relations_graph(_graph(), ["cs:save"], depth=1)
    assert next(n["label"] for n in r["nodes"] if n["id"] == "cs:save") == "NotesController.Save"
    t = relations_graph(_graph(), ["db:col"], depth=4, direction="up", limit=3)
    assert len(t["nodes"]) == 3 and t["truncated"] is True


def test_unknown_start_and_bad_direction_are_safe():
    r = relations_graph(_graph(), ["nope"], direction="sideways")
    assert r["nodes"] == [] and r["direction"] == "both"
