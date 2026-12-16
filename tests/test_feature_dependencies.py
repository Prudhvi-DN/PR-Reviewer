from test_feature_map import _g

from pr_reviewer.analysis.feature_assess import baseline, context
from pr_reviewer.analysis.feature_map import feature_dependencies
from pr_reviewer.graph.model import CONTAINS, Edge, Node


def _with_neighbours():
    """The capacity planner, plus a screen that reads the same data and a screen that embeds the planner."""
    g = _g()
    g.add_node(Node("ts:class:Forecast", "ts_class", "DemandForecastComponent", "webapp", "src/forecast.component.ts"))
    g.add_node(Node("ts:m:fload", "ts_method", "load", "webapp", "src/forecast.component.ts"))
    g.add_edge(Edge("ts:class:Forecast", "ts:m:fload", CONTAINS))
    g.add_edge(Edge("ts:m:fload", "ts:http:get", "calls"))            # same API call as the planner
    g.add_node(Node("ts:class:Sync", "ts_class", "SyncFromForecastComponent", "webapp", "src/sync.component.ts"))
    g.add_edge(Edge("ts:class:Sync", "ts:class:Capacity", "uses"))    # embeds the planner
    return g


def test_other_features_are_found_by_how_they_connect():
    out = feature_dependencies(_with_neighbours(), ["ts:class:Capacity"])
    by = {f["id"]: f for f in out["features"]}
    assert by["ts:class:Sync"]["relation"] == "direct" and by["ts:class:Sync"]["level"] == "high"
    assert by["ts:class:Forecast"]["relation"] == "shared" and by["ts:class:Forecast"]["via"]
    assert "ts:class:Capacity" not in by
    assert out["starts"][0]["label"] == "Capacity planner"


def test_shared_widgets_are_not_features():
    out = feature_dependencies(_with_neighbours(), ["ts:class:Capacity"])
    assert not any(f["id"].startswith("ts:class:Other") for f in out["features"])
    assert not any(f["id"] == "ts:class:Widget" for f in out["features"])


def test_baseline_assessment_needs_no_ai():
    imp = feature_dependencies(_with_neighbours(), ["ts:class:Capacity"])
    out = baseline(imp)
    assert {a["id"] for a in out["affected"]} == {f["id"] for f in imp["features"]}
    assert all(a["risk"] in ("high", "medium", "low") and a["why"] for a in out["affected"])
    ctx = context(imp, "Add a field")
    assert ctx["connected_features"] and "file" not in str(ctx)


def test_ai_answer_may_name_inside_parts_but_only_known_ones(monkeypatch):
    from pr_reviewer.analysis import feature_assess as fa
    from pr_reviewer.config import Settings

    imp = feature_dependencies(_g(), ["ts:class:Capacity"])    # nothing else uses this feature
    known = imp["foundations"][0]["label"]
    monkeypatch.setattr(fa, "_ask", lambda s, c: {"summary": "Contained.", "affected": [{"id": "invented", "risk": "high"}],
        "inside": [{"name": known, "why": "It enforces the limit.", "check": "Save 100 items."}, {"name": "Made up area", "why": "x"}], "questions": []})
    out, note = fa.assess(Settings(OPENAI_API_KEY="k", PRR_OPENAI_MODEL="m"), imp, "raise the limit")
    assert note == "" and out["ai"] and out["affected"] == []
    assert [x["name"] for x in out["inside"]] == [known]


def test_reports_and_integrations_without_a_screen_count_as_features():
    """A procedure that reads the same table but has no screen of its own (a report dataset, an API write) is a dependent;
    a procedure the feature's own repository calls is part of the feature, not a dependent."""
    g = _g()
    g.add_node(Node("db:report", "db_proc", "App.CapacityReportDataset", "database", "Stored Procedures/CapacityReportDataset.sql"))
    g.add_edge(Edge("db:report", "db:table", "references"))
    out = feature_dependencies(g, ["ts:class:Capacity"])
    by = {f["id"]: f for f in out["features"]}
    assert by["db:report"]["relation"] == "data" and by["db:report"]["via"]
    assert "db:proc" not in by, "the feature's own stored procedure is not a separate feature"
    assert baseline(out)["affected"] and any(a["id"] == "db:report" for a in baseline(out)["affected"])


def test_a_table_read_by_dozens_of_procedures_links_nothing():
    """A features or permissions table is read by every kind of procedure: each reader is not a dependent of the feature."""
    g = _g()
    g.add_node(Node("db:features", "db_table", "App.Features", "database", "Tables/Features.sql"))
    g.add_edge(Edge("db:proc", "db:features", "references"))           # the feature's own procedure reads it too
    for i in range(30):
        g.add_node(Node(f"db:p{i}", "db_proc", f"App.Unrelated{i}", "database", f"Stored Procedures/Unrelated{i}.sql"))
        g.add_edge(Edge(f"db:p{i}", "db:features", "references"))
    out = feature_dependencies(g, ["ts:class:Capacity"])
    assert not any(f["id"].startswith("db:p") for f in out["features"])


def test_features_with_the_same_plain_name_are_merged():
    from pr_reviewer.analysis.feature_map import merge_duplicates

    def f(i, via, rel="shared", level="low", score=1, via_feature=None):
        return {"id": i, "label": "Cap plan summary", "relation": rel, "level": level, "score": score, "via": via, "via_feature": via_feature}

    out = merge_duplicates([f("a", ["x"]), f("b", ["x", "y"], rel="direct", level="high", score=4), {**f("c", [], rel="indirect"), "label": "Other", "via_feature": "b"}])
    assert [x["id"] for x in out] == ["a", "c"]
    merged = out[0]
    assert merged["relation"] == "direct" and merged["level"] == "high" and merged["score"] == 4 and merged["via"] == ["x", "y"]
    assert out[1]["via_feature"] == "a", "links to the merged-away box now point at the kept one"


def _ai(monkeypatch, impact_for):
    """Run assess() with a stand-in model that rates each connected feature as `impact_for(feature)` says."""
    from pr_reviewer.analysis import feature_assess as fa
    from pr_reviewer.config import Settings

    imp = feature_dependencies(_with_neighbours(), ["ts:class:Capacity"])
    monkeypatch.setattr(fa, "_ask", lambda s, c: {"summary": "s", "inside": [], "questions": [],
        "affected": [{"id": f["id"], "impact": impact_for(f), "why": "w", "check": "c"} for f in imp["features"]]})
    return fa.assess(Settings(OPENAI_API_KEY="k", PRR_OPENAI_MODEL="m"), imp, "change the limit")[0], imp


def test_answer_is_yes_when_any_feature_is_likely_affected(monkeypatch):
    out, imp = _ai(monkeypatch, lambda f: "likely" if f["relation"] == "direct" else "none")
    assert out["verdict"] == "yes" and out["headline"].startswith("Yes: 1 other feature is likely affected")
    assert [a["risk"] for a in out["affected"]] == ["high", "none"], "likely first, unaffected last"
    assert [a for a in out["affected"] if a["risk"] == "none"][0]["check"] == "", "nothing to check on an unaffected feature"


def test_answer_is_possibly_then_no(monkeypatch):
    out, _ = _ai(monkeypatch, lambda f: "check")
    assert out["verdict"] == "possibly" and out["headline"].startswith("Possibly: 2 other features")
    out, imp = _ai(monkeypatch, lambda f: "none")
    assert out["verdict"] == "no" and out["headline"] == f"No: none of the {len(imp['features'])} connected features should be affected by this change."


def test_a_feature_the_model_skips_is_never_called_safe(monkeypatch):
    from pr_reviewer.analysis import feature_assess as fa
    from pr_reviewer.config import Settings

    imp = feature_dependencies(_with_neighbours(), ["ts:class:Capacity"])
    monkeypatch.setattr(fa, "_ask", lambda s, c: {"summary": "", "affected": [], "inside": [], "questions": []})
    out = fa.assess(Settings(OPENAI_API_KEY="k", PRR_OPENAI_MODEL="m"), imp, "x")[0]
    assert out["verdict"] == "possibly" and {a["id"] for a in out["affected"]} == {f["id"] for f in imp["features"]}
