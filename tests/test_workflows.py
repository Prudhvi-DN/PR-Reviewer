import json

from pr_reviewer.analysis.workflows import Catalog, load_catalog, overview, workflow_impact
from pr_reviewer.graph.model import CONTAINS, Edge, KnowledgeGraph, Node

CATALOG = [
    {"id": "alpha", "name": "Alpha", "summary": "First.", "aliases": ["a"], "match": {"names": ["Alpha"], "paths": []}},
    {"id": "beta", "name": "Beta", "summary": "Second.", "aliases": [], "match": {"names": ["Beta"], "paths": ["beta-module"]}},
    {"id": "gamma", "name": "Gamma", "summary": "Stands alone.", "aliases": [], "match": {"names": ["Gamma"], "paths": []}},
]


def load_catalog_from(items):
    import pathlib
    import tempfile

    p = pathlib.Path(tempfile.mkdtemp()) / "features.json"
    p.write_text(json.dumps({"workflows": items}))
    return load_catalog(p)


def _g(mutual: bool = False) -> KnowledgeGraph:
    """Alpha's service reads two of Beta's tables, so Alpha uses Beta. Gamma touches nothing else."""
    g = KnowledgeGraph()
    add = g.add_node
    add(Node("ts:alpha", "ts_class", "AlphaComponent", "webapp", "src/alpha.component.ts"))
    add(Node("ts:alpha.m", "ts_method", "load", "webapp", "src/alpha.component.ts"))
    add(Node("db:alpha", "db_table", "App.AlphaData", "database", "Tables/AlphaData.sql"))
    add(Node("ts:beta", "ts_class", "BetaComponent", "webapp", "src/beta-module/beta.component.ts"))
    add(Node("ts:beta.m", "ts_method", "load", "webapp", "src/beta-module/beta.component.ts"))
    add(Node("db:beta1", "db_table", "App.BetaOne", "database", "Tables/BetaOne.sql"))
    add(Node("db:beta2", "db_table", "App.BetaTwo", "database", "Tables/BetaTwo.sql"))
    add(Node("ts:gamma", "ts_class", "GammaComponent", "webapp", "src/gamma.component.ts"))
    add(Node("db:gamma", "db_table", "App.GammaData", "database", "Tables/GammaData.sql"))
    g.add_edge(Edge("ts:alpha", "ts:alpha.m", CONTAINS))
    g.add_edge(Edge("ts:beta", "ts:beta.m", CONTAINS))
    g.add_edge(Edge("ts:alpha.m", "db:beta1", "uses"))
    g.add_edge(Edge("ts:alpha.m", "db:beta2", "uses"))
    g.add_edge(Edge("ts:alpha.m", "db:alpha", "uses"))
    if mutual:
        g.add_edge(Edge("ts:beta.m", "db:alpha", "uses"))
        g.add_node(Node("db:alpha2", "db_table", "App.AlphaMore", "database", "Tables/AlphaMore.sql"))
        g.add_edge(Edge("ts:beta.m", "db:alpha2", "uses"))
    return g


def test_catalog_skips_entries_without_an_id_or_name(tmp_path):
    p = tmp_path / "features.json"
    p.write_text(json.dumps({"workflows": [{"id": "x", "name": "X", "match": {"names": ["X"]}}, {"name": "no id"}, {"id": "no-name"}]}))
    assert [w["id"] for w in load_catalog(tmp_path / "missing.json", p)] == ["x"]


def test_a_part_belongs_to_the_workflow_with_the_more_specific_match():
    cat = load_catalog_from(CATALOG + [{"id": "ab", "name": "AlphaBeta", "match": {"names": ["AlphaBeta"]}}])
    g = _g()
    g.add_node(Node("db:ab", "db_table", "App.AlphaBetaLink", "database", "Tables/AlphaBetaLink.sql"))
    c = Catalog(g, cat)
    assert "db:ab" in c.members["ab"] and "db:ab" not in c.members["alpha"] and "db:ab" not in c.members["beta"]


def test_a_feature_that_uses_another_depends_on_it():
    c = Catalog(_g(), load_catalog_from(CATALOG))
    by = {f["id"]: f for f in workflow_impact(c, "beta")["features"]}
    assert by["alpha"]["relation"] == "direct", "Alpha uses Beta, so Alpha depends on Beta"
    assert {f["id"]: f["relation"] for f in workflow_impact(c, "alpha")["features"]}["beta"] == "relied"


def test_features_that_use_each_other_depend_on_each_other():
    c = Catalog(_g(mutual=True), load_catalog_from(CATALOG))
    assert {f["id"]: f["relation"] for f in workflow_impact(c, "beta")["features"]}["alpha"] == "mutual"
    assert [e["kind"] for e in overview(c)["edges"]] == ["mutual"]


def test_a_feature_nothing_else_touches_stands_alone():
    c = Catalog(_g(), load_catalog_from(CATALOG))
    out = workflow_impact(c, "gamma")
    assert out["features"] == [] and out["starts"][0]["label"] == "Gamma"
    assert out["workflow"] is True


def test_a_single_shared_reference_is_not_a_dependency():
    """Alpha reaches two of Beta's tables (a dependency); the same link through just one table is below the bar."""
    g = _g()
    c = Catalog(g, load_catalog_from(CATALOG))
    solo = KnowledgeGraph()
    for n in g.nodes.values():
        solo.add_node(n)
    for e in g.edges():
        if e.dst != "db:beta2":
            solo.add_edge(e)
    c2 = Catalog(solo, load_catalog_from(CATALOG))
    assert workflow_impact(c2, "beta")["features"] == []
    assert workflow_impact(c, "beta")["features"]


def test_risk_counts_the_features_that_use_a_feature():
    c = Catalog(_g(), load_catalog_from(CATALOG))
    risk = {w["id"]: w["risk"] for w in overview(c)["workflows"]}
    assert risk["beta"]["dependents"] == 1 and risk["beta"]["used_by"] == ["Alpha"] and risk["beta"]["level"] == "low"
    assert risk["alpha"]["level"] == "none" and risk["gamma"]["level"] == "none"
    assert risk["alpha"]["relies_on"] == 1
