"""Reverse companion check (a related PR needs something this PR doesn't provide) and `prr audit`."""
from pr_reviewer.report import build_document, gate, pr_status

SVC = "src/app/services/order.service.ts"
CTRL = "src/Shop.Api/Controllers/OrdersController.cs"

EXPORT_CALL = """  getSummary(customerId: number): Observable<OrderSummary[]> {"""
EXPORT_CALL_NEW = """  exportOrders(): Observable<OrderDto[]> {
    return this.http.get<OrderDto[]>(`${this.baseUrl}/export`);
  }

  getSummary(customerId: number): Observable<OrderSummary[]> {"""


def _app_pr_calling_export(ws):
    ws.change("webapp", {SVC: ws.edit("webapp", SVC, EXPORT_CALL, EXPORT_CALL_NEW)})


def _api_pr_adding(ws, route: str):
    action = f"""    [HttpGet("{route}")]
    public ActionResult<List<OrderDto>> Export() => Ok(new List<OrderDto>());

    [HttpGet("customer/{{customerId}}/summary")]"""
    ws.change("webapi", {CTRL: ws.edit("webapi", CTRL, '    [HttpGet("customer/{customerId}/summary")]', action)})


def _unmet(result):
    return [f for f in result.findings if f.rule == "companion-unmet"]


def test_api_pr_is_told_the_related_app_pr_needs_an_endpoint_it_does_not_provide(ws):
    _app_pr_calling_export(ws)
    _api_pr_adding(ws, "exports")                       # typo / different name: the App calls /export
    result = ws.review("webapi", related=[ws.related("webapp")])
    unmet = _unmet(result)
    assert len(unmet) == 1, [f.title for f in result.findings]
    f = unmet[0]
    assert "GET /orders/export" in f.title or "export" in f.title
    assert "#101" in f.title and f.repo == "webapp" and f.file == SVC and f.line > 0
    doc = build_document(result)
    assert any(i["rule"] == "companion-unmet" for i in doc["regressions"])   # listed to verify, not to fix
    for fail_on in ("critical", "high", "medium", "low"):
        assert not gate(doc, fail_on)                    # never fails this PR: the mistake may be in the App PR
    assert pr_status(doc, "medium")[0] == "succeeded"


def test_no_reverse_finding_when_the_api_pr_provides_what_the_app_needs(ws):
    _app_pr_calling_export(ws)
    _api_pr_adding(ws, "export")
    api = ws.review("webapi", related=[ws.related("webapp")])
    assert not _unmet(api), [f.title for f in api.findings]
    # ...and the App PR, reviewed with the API PR related, resolves and lists the API PR as a merge dependency
    app = ws.review("webapp", related=[ws.related("webapi", number=102)])
    assert not [f for f in app.findings if f.rule.startswith("unresolved-")]
    assert app.dependencies and app.dependencies[0]["number"] == 102


def test_the_app_pr_still_reports_the_real_defect_once_the_api_pr_exists(ws):
    _app_pr_calling_export(ws)
    _api_pr_adding(ws, "exports")
    app = ws.review("webapp", related=[ws.related("webapi", number=102)])
    real = [f for f in app.findings if f.rule == "unresolved-http"]
    assert real and not real[0].pending                  # a companion API PR exists and still lacks it


def test_pre_existing_gaps_on_develop_are_not_blamed_on_the_feature(ws):
    # An App call that is broken on develop already is not "needed by the related PR".
    ws.merge_to_develop_remotely("webapp", {SVC: ws.edit("webapp", SVC, EXPORT_CALL, EXPORT_CALL_NEW)})
    from pr_reviewer.builder import sync_baseline
    sync_baseline(ws.settings)
    ws.change("webapp", {"src/app/x.ts": "export const x = 1;\n"})
    _api_pr_adding(ws, "exports")
    result = ws.review("webapi", related=[ws.related("webapp")])
    assert not _unmet(result)


# ── prr audit ────────────────────────────────────────────────────────────────

def _baseline_graph(ws):
    from pr_reviewer.builder import build_graph, load_facts, sync_baseline
    sync_baseline(ws.settings)
    return build_graph(load_facts(ws.settings), sql_layout=ws.settings.sql_layout).graph


def test_audit_of_the_clean_sample_has_no_cross_layer_gaps(ws):
    from pr_reviewer.analysis.audit import audit
    assert [i.to_dict() for i in audit(_baseline_graph(ws))] == []


def test_audit_finds_an_app_call_merged_before_its_api(ws):
    from pr_reviewer.analysis.audit import audit
    ws.merge_to_develop_remotely("webapp", {SVC: ws.edit("webapp", SVC, EXPORT_CALL, EXPORT_CALL_NEW)})
    items = audit(_baseline_graph(ws))
    http = [i for i in items if i.kind == "http"]
    assert len(http) == 1, [i.to_dict() for i in items]
    i = http[0]
    assert i.repo == "webapp" and i.provider == "webapi" and i.file == SVC and i.line > 0
    assert "export" in i.target and "orders controller exists but has no matching action" in i.cause


def test_audit_finds_a_column_dropped_while_the_api_still_maps_it(ws):
    from pr_reviewer.analysis.audit import audit
    orders = ws.repo("database") / "Tables" / "Orders.sql"
    text = orders.read_text().replace("    [Status] NVARCHAR(20) NULL,\n", "")
    ws.merge_to_develop_remotely("database", {"Tables/Orders.sql": text})
    items = audit(_baseline_graph(ws))
    ef = [i for i in items if i.kind == "ef_column"]
    assert ef and ef[0].repo == "webapi" and "status" in ef[0].target.lower(), [i.to_dict() for i in items]
    # the proc that reads it is a same-layer gap: only with --all
    assert not [i for i in items if i.repo == "database"]
    assert [i for i in audit(_baseline_graph(ws), include_same_layer=True) if i.repo == "database"]


def test_audit_cli_formats_and_exit_code(ws, tmp_path, monkeypatch):
    import json
    from typer.testing import CliRunner
    from pr_reviewer import cli
    ws.merge_to_develop_remotely("webapp", {SVC: ws.edit("webapp", SVC, EXPORT_CALL, EXPORT_CALL_NEW)})
    monkeypatch.setattr(cli, "get_settings", lambda: ws.settings)
    runner = CliRunner()
    r = runner.invoke(cli.app, ["audit", "--format", "json"])
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout[r.stdout.index("{"):])
    assert doc["count"] == 1 and doc["items"][0]["kind"] == "http"
    r = runner.invoke(cli.app, ["audit", "--fail-if-found", "--out", str(tmp_path / "a.md"), "--format", "markdown"])
    assert r.exit_code == 1 and "Baseline audit" in (tmp_path / "a.md").read_text()
    r = runner.invoke(cli.app, ["audit", "--kind", "ef_column", "--fail-if-found"])
    assert r.exit_code == 0, r.output


def test_audit_triage_static_files_whitespace_and_unknown_controllers(ws):
    from pr_reviewer.analysis.audit import audit
    extra = """  init(): Observable<any> { return this.http.get<any>('appsettings.json'); }
  bad(): Observable<any> { return this.http.post<any>(`${this.baseUrl}/export `, {}); }
  gone(): Observable<any> { return this.http.get<any>(`${environment.apiUrl}/invoices/list`); }

  getSummary(customerId: number): Observable<OrderSummary[]> {"""
    ws.merge_to_develop_remotely("webapp", {SVC: ws.edit("webapp", SVC, EXPORT_CALL, extra)})
    g = _baseline_graph(ws)
    items = {i.target.strip(): i.cause for i in audit(g) if i.kind == "http"}
    assert not any("appsettings" in t for t in items)                   # a file, not an API call
    assert any("whitespace" in c for c in items.values()), items
    assert any("no such controller" in c for t, c in items.items() if "invoices" in t), items
    assert any("appsettings" in i.target for i in audit(g, include_same_layer=True))
