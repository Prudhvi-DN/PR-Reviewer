"""Committed secrets are flagged and never leave the machine unmasked."""
from pr_reviewer.analysis.changeset import ChangeSet, FileChange
from pr_reviewer.analysis.llm_review import build_prompt, normalize_report
from pr_reviewer.analysis.impact import Impact
from pr_reviewer.analysis.secrets import MASK, find_committed_secrets, redact

# Fake, well-formed values (not real credentials).
GOOGLE_KEY = "AIza" + "Sy" + "A" * 33
CLIENT_SECRET = "GOCSPX-" + "b" * 28
CONFIG = (
    '{\n  "Google": {\n    "ClientId": "1234-abc.apps.googleusercontent.com",\n'
    f'    "ClientSecret": "{CLIENT_SECRET}",\n    "ApiKey": "{GOOGLE_KEY}"\n  }},\n'
    '  "Db": "Server=sql01;Database=App;User Id=app;Password=S3cr3t!Pass;",\n'
    '  "Placeholder": {"Password": "${DB_PASSWORD}", "Token": "<your-token>"}\n}\n'
)


def _cs():
    return ChangeSet("webapi", [FileChange("Api/appsettings.Development.json", "added", None, None, CONFIG)])


def test_committed_secrets_are_a_critical_finding_without_values():
    [f] = find_committed_secrets(_cs())
    assert f.severity == "critical" and f.category == "security" and f.line == 4
    text = f.title + f.message + " ".join(e.name for e in f.evidence)
    for secret in (GOOGLE_KEY, CLIENT_SECRET, "S3cr3t!Pass"):
        assert secret not in text
    assert "Google API key" in f.message or any("Google API key" in e.name for e in f.evidence)


def test_redaction_masks_values_keeps_keys_and_placeholders():
    out = redact(CONFIG)
    for secret in (GOOGLE_KEY, CLIENT_SECRET, "S3cr3t!Pass"):
        assert secret not in out
    assert '"ClientSecret": "' + MASK in out and "Password=" + MASK in out
    assert "${DB_PASSWORD}" in out and "<your-token>" in out          # placeholders untouched
    assert "1234-abc.apps.googleusercontent.com" in out               # client ids are not secrets


def test_llm_prompt_never_contains_secret_values():
    prompt = build_prompt(_cs(), [], Impact({}, []), lambda r, p: None, 60_000, {})
    for secret in (GOOGLE_KEY, CLIENT_SECRET, "S3cr3t!Pass"):
        assert secret not in prompt
    assert MASK in prompt


def test_report_anchors_and_duplicates_are_normalised():
    cs = ChangeSet("webapi", [FileChange("Api/Orders/OrderService.cs", "modified", None, "a\nb\n", "a\nB\n")])
    rep = normalize_report({
        "security": [{"title": "SQL injection in order search", "severity": "critical", "file": "b/Api/Orders/OrderService.cs",
                      "line": 2, "problem": "User input is concatenated into the SQL query text."}],
        "blockers": [{"title": "SQL injection in order search query", "severity": "high", "file": "OrderService.cs",
                      "line": 2, "problem": "User input concatenated into SQL query text allows injection."}],
        "regression_risks": [{"title": "Totals change", "severity": "medium", "file": "/Api/Orders/OrderService.cs",
                              "line": 0, "problem": "Rounding differs for existing invoices."}],
    }, cs)
    assert rep["security"][0]["file"] == "Api/Orders/OrderService.cs"
    assert rep["blockers"] == []                                       # same issue already under security
    assert rep["regression_risks"][0]["file"] == "Api/Orders/OrderService.cs"


def test_regression_with_same_anchor_as_blocker_is_merged():
    cs = ChangeSet("webapi", [FileChange("Repo.cs", "modified", None, "a\nb\n", "a\nB\n")])
    rep = normalize_report({
        "blockers": [{"title": "Filter removed", "severity": "high", "file": "Repo.cs", "line": 2, "problem": "Inactive rows returned."}],
        "regression_risks": [{"title": "Screens show retired plans", "severity": "medium", "file": "Repo.cs", "line": 2,
                              "problem": "Callers expect only current plans.", "affected": ["Angular: GET /plans"]}],
    }, cs)
    assert rep["regression_risks"] == [] and rep["blockers"][0]["affected"] == ["Angular app: GET /plans"]


def test_ai_affected_areas_use_layer_names():
    from pr_reviewer.analysis.llm_review import _layer_label

    assert _layer_label("angular-webapp: planner.service.ts") == "Angular app: planner.service.ts"
    assert _layer_label("webapi: CpPlanController") == "Web API: CpPlanController"
    assert _layer_label("SQL Server: app.CpPlan") == "Database: app.CpPlan"
    assert _layer_label("Something else") == "Something else"
