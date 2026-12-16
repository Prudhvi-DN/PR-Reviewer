"""AI advice must not hide a missing companion PR; the PR comment names the affected files; AI authz advice is optional."""
from pr_reviewer.analysis.llm_review import drop_authz_items
from pr_reviewer.analysis.rules import Finding
from pr_reviewer.report import build_document, gate, render_markdown
from pr_reviewer.report.document import pr_status

from test_review_scenarios import _CALLER, _missing_proc


def test_ai_advice_cannot_turn_a_waiting_pr_green(ws):
    ws.change("webapi", {"src/Shop.Api/Services/ReportCaller.cs": _CALLER})
    result = ws.review("webapi")
    assert _missing_proc(result)
    result.findings.append(Finding(rule="ai-regression-risk", severity="low", title="Untyped response", message="x",
                                   repo="webapi", file="src/Shop.Api/Services/ReportCaller.cs", line=1, source="llm",
                                   category="regression-risk", confidence=0.7))
    doc = build_document(result)
    assert doc["awaiting"] and doc["verdict"] == "Awaiting companion changes"
    assert pr_status(doc, "critical")[0] == "pending"


def test_status_stays_pending_while_anything_is_awaiting_even_with_review_items():
    doc = {"verdict": "Review recommended", "risk": {"level": "low", "score": 10}, "issues": [],
           "regressions": [{"severity": "low", "source": "Knowledge graph", "rule": "x"}],
           "awaiting": [{"severity": "high", "rule": "unresolved-http"}]}
    assert not gate(doc, "critical")
    assert pr_status(doc, "critical")[0] == "pending"
    doc["awaiting"] = []
    assert pr_status(doc, "critical")[0] == "succeeded"


def test_pr_comment_lists_the_affected_files(ws):
    path = "src/Shop.Api/Models/OrderDto.cs"
    ws.change("webapi", {path: ws.edit("webapi", path,
                                       'public string Status { get; set; } = "";\n    public decimal Total',
                                       'public string OrderStatus { get; set; } = "";\n    public decimal Total')})
    doc = build_document(ws.review("webapi"))
    md = render_markdown(doc)
    assert "**Where:**" in md
    where = md.split("**Where:**", 1)[1].splitlines()[0]
    assert ".ts" in where or ".html" in where            # the exact Angular files, not only a count
    assert "Update every reference" in doc["issues"][0]["resolution"]


def test_authorization_advice_from_the_ai_is_dropped_by_default():
    report = {"security": [{"title": "Missing authorization check on lookup", "problem": "x"},
                           {"title": "SQL built from user input", "problem": "x"}],
              "blockers": [{"title": "Endpoint lacks role check", "problem": "x"}],
              "regression_risks": [{"title": "Callers break", "problem": "no permission needed"}]}
    out = drop_authz_items(report)
    assert [i["title"] for i in out["security"]] == ["SQL built from user input"]
    assert out["blockers"] == [] and out["regression_risks"] == []
    assert len(report["security"]) == 2                  # input untouched


def test_default_gate_level_is_high_so_a_changes_required_verdict_fails_the_status():
    from pr_reviewer.config import Settings

    assert Settings(_env_file=None).fail_on == "high"
    doc = {"verdict": "Changes required", "risk": {"level": "high", "score": 60}, "awaiting": [], "regressions": [],
           "issues": [{"severity": "high", "source": "Knowledge graph", "rule": "db-proc-params-change"}]}
    assert gate(doc, "high") and pr_status(doc, "high")[0] == "failed"
    assert not gate(doc, "critical")                      # the old default let this one through


def test_sql_layout_is_detected_from_the_folders():
    from pr_reviewer.builder import detect_sql_layout
    from pr_reviewer.graph.model import FileFacts

    def facts(*paths):
        return {("database", p): FileFacts(repo="database", path=p) for p in paths}

    big = [f"dbo/Tables/T{i}.sql" for i in range(15)] + [f"dbo/Stored Procedures/P{i}.sql" for i in range(10)]
    assert detect_sql_layout(facts(*big, "Release/1.17/x.sql", "Release/V2__y.sql")) == "ssdt"
    assert detect_sql_layout(facts("dbo/Tables/A.sql", "dbo/Tables/B.sql", "dbo/Stored Procedures/C.sql")) == "path"  # tiny
    assert detect_sql_layout(facts("db/V1__a.sql", "db/V2__b.sql", "db/V3__c.sql")) == "migrations"
    assert detect_sql_layout(facts("scripts/a.sql", "scripts/b.sql", "scripts/c.sql")) == "path"
    assert detect_sql_layout({}) == "path"
