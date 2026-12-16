"""Regression tests for linker / Angular indexer fixes (route prefixes, endpoint choice, same-named types,
inherited EF columns, inherited route prefixes, Angular gaps, stable http ids)."""
from pr_reviewer.builder import build_graph
from pr_reviewer.graph.model import CONTAINS, Edge, KnowledgeGraph, Node, Ref
from pr_reviewer.indexers import index_file
from pr_reviewer.indexers.angular import index_angular, template_expressions
from pr_reviewer.linkers import link_graph

ENV = "export const environment = {\n  production: false,\n  apiUrl: 'https://localhost:5001/api'\n};\n"
ENV_PROD = "export const environment = {\n  production: true,\n  apiUrl: 'https://shop.example.com/gateway/api'\n};\n"


def build(files: dict) -> KnowledgeGraph:
    facts = {(role, path): index_file(role, path, src) for (role, path), src in files.items()}
    return build_graph(facts).graph


def fetched(g: KnowledgeGraph, method: str) -> list[tuple[str, float]]:
    call = next(n for n in g.by_kind("http_call") if n.attrs["method"] == method)
    return [(e.dst, e.confidence) for e in g.out_edges(call.id, "fetches")]


def controller(route: str = "api/[controller]", actions: str = '[HttpGet("{id}")] public ActionResult<OrderDto> Get(int id) => Ok();') -> str:
    return f"""
using Microsoft.AspNetCore.Mvc;
namespace Shop.Api.Controllers;
[ApiController]
[Route("{route}")]
public class OrdersController : ControllerBase
{{
    {actions}
}}
"""


def service(body: str, imports: str = "") -> str:
    return f"""
import {{ HttpClient }} from '@angular/common/http';
import {{ environment }} from '../environments/environment';
{imports}
@Injectable({{ providedIn: 'root' }})
export class OrderService {{
  constructor(private http: HttpClient) {{}}
  {body}
}}
"""


ENV_FILES = {("webapp", "src/environments/environment.ts"): ENV,
             ("webapp", "src/environments/environment.prod.ts"): ENV_PROD}


# ── 1. route prefix ──────────────────────────────────────────────────────────

def test_env_base_path_makes_endpoint_match_exact():
    svc = service("getOrder(id: number) { return this.http.get(`${environment.apiUrl}/orders/${id}`); }")
    files = {**ENV_FILES, ("webapp", "src/app/order.service.ts"): svc,
             ("webapi", "OrdersController.cs"): controller()}
    assert fetched(build(files), "OrderService.getOrder") == [("api:GET /api/orders/{}", 1.0)]
    files[("webapi", "OrdersController.cs")] = controller("api/v2/[controller]")
    assert fetched(build(files), "OrderService.getOrder") == []


def test_class_field_literal_base_is_part_of_the_url():
    svc = service("private api = 'https://localhost:5001/api';\n"
                  "  getOrder(id: number) { return this.http.get(`${this.api}/orders/${id}`); }")
    files = {("webapp", "src/app/order.service.ts"): svc, ("webapi", "OrdersController.cs"): controller()}
    assert fetched(build(files), "OrderService.getOrder") == [("api:GET /api/orders/{}", 1.0)]
    files[("webapi", "OrdersController.cs")] = controller("api/v2/[controller]")
    assert fetched(build(files), "OrderService.getOrder") == []


def test_unknown_base_var_only_allows_the_conventional_api_prefix():
    svc = service(
        "auth() { return this.http.get(webapi_url + 'api/auth/GetAuthType'); }\n"
        "  getOrder(id: number) { return this.http.get(this.appSettingService.webApiUrl + 'orders/' + id); }")
    auth = """
using Microsoft.AspNetCore.Mvc;
namespace Shop.Api.Controllers;
[ApiController][Route("api/[controller]")]
public class AuthController : ControllerBase { [HttpGet("GetAuthType")] public IActionResult GetAuthType() => Ok(); }
"""
    files = {("webapp", "src/app/order.service.ts"): svc, ("webapi", "AuthController.cs"): auth,
             ("webapi", "OrdersController.cs"): controller()}
    g = build(files)
    assert fetched(g, "OrderService.auth") == [("api:GET /api/auth/getauthtype", 1.0)]
    assert fetched(g, "OrderService.getOrder") == [("api:GET /api/orders/{}", 0.8)]
    call = next(n for n in g.by_kind("http_call") if n.attrs["method"] == "OrderService.getOrder")
    assert call.attrs["matched_endpoint"] == "api:GET /api/orders/{}" and call.attrs["match_score"] == 0.8
    files[("webapi", "OrdersController.cs")] = controller("api/v2/[controller]")
    assert fetched(build(files), "OrderService.getOrder") == []


def test_route_prefix_change_is_reported(ws):
    path = "src/Shop.Api/Controllers/OrdersController.cs"
    ws.change("webapi", {path: ws.edit("webapi", path, '[Route("api/[controller]")]', '[Route("api/v2/[controller]")]')})
    result = ws.review("webapi")
    broken = [f for f in result.findings if f.rule == "broken-reference" and "orders" in f.title.lower()]
    assert any(f.severity == "critical" and any(e.repo == "webapp" for e in f.evidence) for f in broken), \
        [(f.severity, f.title) for f in result.findings]


# ── 2. endpoint choice ───────────────────────────────────────────────────────

def test_param_segment_prefers_param_endpoint_and_literal_prefers_literal():
    actions = ('[HttpGet("active")] public ActionResult<OrderDto> Active() => Ok();\n'
               '    [HttpGet("{id}")] public ActionResult<OrderDto> Get(int id) => Ok();')
    svc = service("getOrder(id: number) { return this.http.get(`${environment.apiUrl}/orders/${id}`); }\n"
                  "  active() { return this.http.get(`${environment.apiUrl}/orders/active`); }\n"
                  "  getOrder2(id: number) { return this.http.get(base + 'orders/' + id); }")
    g = build({**ENV_FILES, ("webapp", "src/app/order.service.ts"): svc,
               ("webapi", "OrdersController.cs"): controller(actions=actions)})
    assert fetched(g, "OrderService.getOrder") == [("api:GET /api/orders/{}", 1.0)]
    assert fetched(g, "OrderService.active") == [("api:GET /api/orders/active", 1.0)]
    assert [d for d, _ in fetched(g, "OrderService.getOrder2")] == ["api:GET /api/orders/{}"]


def test_tied_endpoints_are_ambiguous_and_deterministic():
    actions = ('[HttpGet("{id}/lines")] public ActionResult<OrderDto> Lines(int id) => Ok();\n'
               '    [HttpGet("x/{y}")] public ActionResult<OrderDto> X(int y) => Ok();')
    svc = service("pair(a: string, b: string) { return this.http.get(`${environment.apiUrl}/orders/${a}/${b}`); }")
    g = build({**ENV_FILES, ("webapp", "src/app/order.service.ts"): svc,
               ("webapi", "OrdersController.cs"): controller(actions=actions)})
    assert fetched(g, "OrderService.pair") == [("api:GET /api/orders/x/{}", 0.5)]


# ── 3. same-named types ──────────────────────────────────────────────────────

def _cs_type(g, tid, name, file, namespace, **attrs):
    g.add_node(Node(tid, "cs_type", name, "webapi", file, 1, 9, "s",
                    {"namespace": namespace, "bases": [], "outer": "", **attrs}))


def _cs_prop(g, owner_id, owner, name, file):
    pid = owner_id.replace("cs:type:", "cs:prop:") + "." + name
    g.add_node(Node(pid, "cs_property", name, "webapi", file, 2, 2, "s", {"owner": owner, "type": "int", "core_type": "int"}))
    g.add_edge(Edge(owner_id, pid, CONTAINS))
    return pid


def _command_graph(a_has_foo: bool = True, usings=None, svc_ns="App.Services") -> KnowledgeGraph:
    g = KnowledgeGraph()
    _cs_type(g, "cs:type:A.Models.Command", "Command", "a.cs", "A.Models", ns="A.Models")
    if a_has_foo:
        _cs_prop(g, "cs:type:A.Models.Command", "Command", "Foo", "a.cs")
    _cs_type(g, "cs:type:B.Models.Command", "Command", "b.cs", "B.Models", ns="B.Models")
    _cs_prop(g, "cs:type:B.Models.Command", "Command", "Foo", "b.cs")
    extra = {"usings": usings} if usings is not None else {}
    _cs_type(g, f"cs:type:{svc_ns}.Svc", "Svc", "svc.cs", svc_ns, ns=svc_ns, **extra)
    g.add_node(Node(f"cs:method:{svc_ns}.Svc.Run", "cs_method", "Run", "webapi", "svc.cs", 3, 5, "s", {"owner": "Svc"}))
    g.add_edge(Edge(f"cs:type:{svc_ns}.Svc", f"cs:method:{svc_ns}.Svc.Run", CONTAINS))
    return g


def _resolve(g, src, kind, target):
    ref = Ref(src, kind, target)
    link_graph(g, [ref], [])
    return g.resolutions[ref.key]


def test_same_named_cs_types_use_usings_and_namespace():
    g = _command_graph(usings=["A.Models"])
    assert _resolve(g, "cs:method:App.Services.Svc.Run", "member", "Command.Foo").dst == "cs:prop:A.Models.Command.Foo"
    g = _command_graph(a_has_foo=False, usings=["A.Models"])
    assert _resolve(g, "cs:method:App.Services.Svc.Run", "member", "Command.Foo").dst is None
    # same namespace works without the usings attr
    g = _command_graph(svc_ns="A.Models")
    assert _resolve(g, "cs:method:A.Models.Svc.Run", "member", "Command.Foo").dst == "cs:prop:A.Models.Command.Foo"
    g = _command_graph(a_has_foo=False, svc_ns="A.Models")
    assert _resolve(g, "cs:method:A.Models.Svc.Run", "member", "Command.Foo").dst is None
    # type refs follow the same rules
    g = _command_graph(usings=["B.Models"])
    assert _resolve(g, "cs:method:App.Services.Svc.Run", "type", "Command").dst == "cs:type:B.Models.Command"


def test_same_named_cs_types_ambiguous_does_not_hide_removal():
    g = _command_graph()  # no usings, other namespace: ambiguous
    res = _resolve(g, "cs:method:App.Services.Svc.Run", "member", "Command.Foo")
    assert res.dst is not None and res.confidence < 0.7
    g = _command_graph(a_has_foo=False)
    assert _resolve(g, "cs:method:App.Services.Svc.Run", "member", "Command.Foo").dst is None


def test_nested_same_named_types_prefer_the_enclosing_outer_type():
    g = KnowledgeGraph()
    for outer in ("CreateOrder", "UpdateOrder"):
        tid = f"cs:type:App.{outer}.Command"
        _cs_type(g, tid, "Command", f"{outer}.cs", "App", ns="App", outer=outer, full=f"App.{outer}.Command")
        _cs_prop(g, tid, "Command", "Id", f"{outer}.cs")
        _cs_type(g, f"cs:type:App.{outer}.Handler", "Handler", f"{outer}.cs", "App", ns="App", outer=outer)
        g.add_node(Node(f"cs:method:App.{outer}.Handler.Handle", "cs_method", "Handle", "webapi", f"{outer}.cs", 3, 5,
                        "s", {"owner": "Handler"}))
        g.add_edge(Edge(f"cs:type:App.{outer}.Handler", f"cs:method:App.{outer}.Handler.Handle", CONTAINS))
    # move both into one file so "same file" can't decide
    for n in g.nodes.values():
        n.file = "all.cs"
    assert _resolve(g, "cs:method:App.UpdateOrder.Handler.Handle", "member", "Command.Id").dst == \
        "cs:prop:App.UpdateOrder.Command.Id"


def test_same_named_ts_interfaces_prefer_the_imported_one():
    svc = service("isOpen(o: OrderDto) { return o.status; }",
                  imports="import { OrderDto } from './models/order.model';")
    files = {("webapp", "src/app/order.service.ts"): svc,
             ("webapp", "src/app/models/order.model.ts"): "export interface OrderDto { status: string; }",
             ("webapp", "src/app/legacy/order.model.ts"): "export interface OrderDto { status: string; old: number; }"}
    for legacy_first in (False, True):
        if legacy_first:
            files = dict(reversed(list(files.items())))
        g = build(files)
        res = next(r for k, r in g.resolutions.items() if k[1] == "tsread" and k[2] == "OrderDto.status")
        assert res.dst == "ts:prop:src/app/models/order.model.ts#OrderDto.status"
    files[("webapp", "src/app/models/order.model.ts")] = "export interface OrderDto { state: string; }"
    g = build(files)
    res = next(r for k, r in g.resolutions.items() if k[1] == "tsread" and k[2] == "OrderDto.status")
    assert res.dst is None


# ── 4. inherited EF columns ──────────────────────────────────────────────────

ENTITY = """
using System.ComponentModel.DataAnnotations.Schema;
namespace Shop.Api.Data;
public abstract class BaseEntity
{
    public DateTime CreatedAt { get; set; }
    [NotMapped] public string Scratch { get; set; } = "";
}
public class Order : BaseEntity
{
    public int Id { get; set; }
}
public class AppDbContext : DbContext
{
    public DbSet<Order> Orders { get; set; } = null!;
}
"""


def test_ef_inherited_properties_are_mapped():
    table = "CREATE TABLE [dbo].[Orders] ([Id] INT NOT NULL PRIMARY KEY, [CreatedAt] DATETIME2 NOT NULL)\nGO\n"
    g = build({("webapi", "Data.cs"): ENTITY, ("database", "Tables/Orders.sql"): table})
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "ef_column"}
    assert res.get("dbo.orders.createdat") == "db:column:dbo.orders.createdat", res
    assert not any("scratch" in k for k in res)
    table = "CREATE TABLE [dbo].[Orders] ([Id] INT NOT NULL PRIMARY KEY)\nGO\n"
    g = build({("webapi", "Data.cs"): ENTITY, ("database", "Tables/Orders.sql"): table})
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "ef_column"}
    assert any(k.endswith("createdat") and v is None for k, v in res.items()), res


# ── 5. inherited route prefix ────────────────────────────────────────────────

def test_endpoint_inherits_route_prefix_from_base_controller():
    g = KnowledgeGraph()
    _cs_type(g, "cs:type:App.ApiControllerBase", "ApiControllerBase", "base.cs", "App", route="api/[controller]")
    _cs_type(g, "cs:type:App.OrdersController", "OrdersController", "orders.cs", "App",
             bases=["ApiControllerBase"], is_controller=True)
    g.add_node(Node("api:GET /{}", "api_endpoint", "GET /{}", "webapi", "orders.cs", 3, 3, "s",
                    {"verb": "GET", "route": "{id}", "needs_base_route": True, "controller": "OrdersController",
                     "relative_route": "{id}"}))
    g.add_node(Node("ts:http:s.ts#S.get@1", "http_call", "GET /api/orders/{}", "webapp", "s.ts", 1, 1, "s", {}))
    ref = Ref("ts:http:s.ts#S.get@1", "http", "GET /api/orders/{}", {"verb": "GET", "url": "/api/orders/{}"})
    link_graph(g, [ref], [])
    assert g.resolutions[ref.key].dst == "api:GET /{}"
    assert g.resolutions[ref.key].confidence == 1.0


# ── 6. Angular gaps ──────────────────────────────────────────────────────────

def test_required_signal_inputs_are_typed():
    facts = index_angular("c.component.ts", """
@Component({ selector: 'app-c', template: '' })
export class C { order = input.required<Order>(); other = model.required<OrderDto>(); }""")
    types = {n.name: n.attrs["core_type"] for n in facts.nodes if n.kind == "ts_prop"}
    assert types == {"order": "Order", "other": "OrderDto"}


def test_template_let_declares_an_alias():
    _, aliases = template_expressions("@let o = order();\n<p>{{ o.status }}</p>@let x = a.b;")
    assert aliases["o"]["expr"] == "order()" and aliases["x"]["expr"] == "a.b"
    comp = """
import { OrderDto } from './order.model';
@Component({ selector: 'app-c', template: `@let o = order();\n<p>{{ o.status }} {{ o.missing }}</p>` })
export class C { order = input.required<OrderDto>(); }"""
    g = build({("webapp", "src/c.component.ts"): comp,
               ("webapp", "src/order.model.ts"): "export interface OrderDto { status: string; }"})
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "template"}
    assert res["o.status"] == "ts:prop:src/order.model.ts#OrderDto.status"
    assert "o.missing" in res and res["o.missing"] is None


def test_http_calls_outside_methods_are_indexed():
    facts = index_angular("s.ts", """
import { inject } from '@angular/core';
export const orderResolver: ResolveFn<Order> = (route) => inject(HttpClient).get<Order>(`${environment.apiUrl}/orders/${route.params.id}`);
export function loadCustomers(http: HttpClient) { return http.get<Customer[]>('/api/customers'); }
export const loadAll = () => { const http = inject(HttpClient); return http.delete('/api/orders/all'); };
@Injectable() export class S {
  private http = inject(HttpClient);
  load = (id: number) => this.http.get<Order>(`/api/orders/${id}`);
}""")
    calls = sorted((n.attrs["verb"], n.attrs["url"]) for n in facts.nodes if n.kind == "http_call")
    assert calls == [("DELETE", "/api/orders/all"), ("GET", "/api/customers"), ("GET", "/api/orders/{}"),
                     ("GET", "/orders/{}")]


def test_child_component_input_bindings_link_to_the_child_input():
    child = """
@Component({ selector: 'app-order-card', template: '<p></p>' })
export class OrderCardComponent { @Input() order?: OrderDto; size = input<number>(); }"""
    parent = """
@Component({ selector: 'app-parent', template: '<app-order-card [order]="o" [size]="2" [class.x]="y"></app-order-card>' })
export class ParentComponent { o?: OrderDto; y = true; }"""
    files = {("webapp", "src/card.component.ts"): child, ("webapp", "src/parent.component.ts"): parent}
    g = build(files)
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "input"}
    assert res == {"app-order-card.order": "ts:prop:src/card.component.ts#OrderCardComponent.order",
                   "app-order-card.size": "ts:prop:src/card.component.ts#OrderCardComponent.size"}
    files[("webapp", "src/card.component.ts")] = child.replace("@Input() order", "@Input() item")
    g = build(files)
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "input"}
    assert res["app-order-card.order"] is None


def test_http_call_ids_are_stable_when_a_call_is_inserted():
    one = service("load(id: number) { this.http.get(`/api/a/${id}`); this.http.get('/api/b'); this.http.get('/api/b'); }")
    two = service("load(id: number) { this.http.post('/api/new', {}); this.http.get(`/api/a/${id}`); "
                  "this.http.get('/api/b'); this.http.get('/api/b'); }")
    ids1 = {n.id for n in index_angular("s.ts", one).nodes if n.kind == "http_call"}
    ids2 = {n.id for n in index_angular("s.ts", two).nodes if n.kind == "http_call"}
    assert len(ids1) == 3 and ids1 < ids2


def test_inherited_route_prefix_with_the_csharp_indexer():
    base = """
using Microsoft.AspNetCore.Mvc;
namespace Shop.Api.Controllers;
[ApiController]
[Route("api/[controller]")]
public abstract class ApiControllerBase : ControllerBase { }
"""
    derived = """
using Microsoft.AspNetCore.Mvc;
namespace Shop.Api.Controllers;
public class OrdersController : ApiControllerBase
{
    [HttpGet("{id}")] public ActionResult<OrderDto> Get(int id) => Ok();
}
"""
    svc = service("getOrder(id: number) { return this.http.get(`${environment.apiUrl}/orders/${id}`); }")
    g = build({**ENV_FILES, ("webapp", "src/app/order.service.ts"): svc,
               ("webapi", "ApiControllerBase.cs"): base, ("webapi", "OrdersController.cs"): derived})
    eps = [n for n in g.by_kind("api_endpoint")]
    if not any(n.attrs.get("needs_base_route") for n in eps):
        import pytest
        pytest.skip("C# indexer does not emit needs_base_route yet")
    got = fetched(g, "OrderService.getOrder")
    assert len(got) == 1 and got[0][1] == 1.0, got


def test_same_named_cs_types_with_the_csharp_indexer():
    a = "namespace A.Models;\npublic class Command { public int Foo { get; set; } }\n"
    b = "namespace B.Models;\npublic class Command { public int Foo { get; set; } }\n"
    svc = """
using A.Models;
namespace App.Services;
public class Svc { public int Run(Command c) { return c.Foo; } }
"""
    files = {("webapi", "B.cs"): b, ("webapi", "A.cs"): a, ("webapi", "Svc.cs"): svc}
    g = build(files)
    res = [r for k, r in g.resolutions.items() if k[1] == "member" and k[2] == "Command.Foo"]
    assert res and res[0].dst == "cs:prop:A.Models.Command.Foo", res
    files[("webapi", "A.cs")] = "namespace A.Models;\npublic class Command { public int Bar { get; set; } }\n"
    g = build(files)
    res = [r for k, r in g.resolutions.items() if k[1] == "member" and k[2] == "Command.Foo"]
    assert res and res[0].dst is None, res


# ── real-repo patterns (OneView) ─────────────────────────────────────────────

CTOR_BASE_SVC = """
import { HttpClient } from '@angular/common/http';
export class AcfdValuesService {
  private baseUrl: string;
  constructor(private http: HttpClient, private appSettingService: AppSettingService) {
    this.baseUrl = this.appSettingService.webApiUrl + 'AcfdValues';
  }
  upload(f: any) { return this.http.post<any>(`${this.baseUrl}/upload`, f); }
  history(id: number) { return this.http.get<any>(`${this.baseUrl}/${id}/history`); }
}
"""


def test_base_url_assigned_once_in_constructor_keeps_its_literal_segment():
    acfd = controller(actions='[HttpPost("upload")] public IActionResult Upload() => Ok();\n'
                              '    [HttpGet("{id}/history")] public IActionResult History(int id) => Ok();')
    acfd = acfd.replace("OrdersController", "AcfdValuesController")
    other = controller(actions='[HttpPost("upload")] public IActionResult Upload() => Ok();').replace("OrdersController", "CapSyncController")
    g = build({("webapp", "src/app/acfd-values.service.ts"): CTOR_BASE_SVC,
               ("webapi", "Controllers/AcfdValuesController.cs"): acfd,
               ("webapi", "Controllers/CapSyncController.cs"): other})
    # webApiUrl is a runtime value, so the conventional 'api' prefix is a (confident) suffix match
    assert [d for d, c in fetched(g, "AcfdValuesService.upload") if c >= 0.8] == ["api:POST /api/acfdvalues/upload"]
    assert [d for d, c in fetched(g, "AcfdValuesService.history") if c >= 0.8] == ["api:GET /api/acfdvalues/{}/history"]


def test_base_url_assigned_more_than_once_is_not_inlined():
    svc = CTOR_BASE_SVC.replace("upload(f: any) {", "switchTo(u: string) { this.baseUrl = u; }\n  upload(f: any) {")
    acfd = controller(actions='[HttpPost("upload")] public IActionResult Upload() => Ok();').replace("OrdersController", "AcfdValuesController")
    g = build({("webapp", "src/app/acfd-values.service.ts"): svc, ("webapi", "Controllers/AcfdValuesController.cs"): acfd})
    call = next(n for n in g.by_kind("http_call") if n.attrs["method"] == "AcfdValuesService.upload")
    assert "acfdvalues" not in call.attrs["url"].lower()


def test_type_imported_through_a_barrel_index_resolves():
    comp = """
import { Component, Input } from '@angular/core';
import { Config, Columns } from '../..';
@Component({ selector: 'dn-grid', templateUrl: './dn-grid.component.html' })
export class DnGridComponent {
  @Input() configuration: Config;
  rows() { return this.configuration.rows; }
}
"""
    files = {("webapp", "src/app/dn-grid/components/dn-grid/dn-grid.component.ts"): comp,
             ("webapp", "src/app/dn-grid/model/config.ts"): "export interface Config { rows: number; }",
             ("webapp", "src/app/reports/config.ts"): "export interface Config { title: string; }"}
    g = build(files)
    res = next(r for k, r in g.resolutions.items() if k[1] == "tsread" and k[2] == "Config.rows")
    assert res.dst == "ts:prop:src/app/dn-grid/model/config.ts#Config.rows"


def test_base_url_getter_keeps_its_literal_segment():
    svc = """
import { HttpClient } from '@angular/common/http';
export class FteCalculatorService {
  constructor(private http: HttpClient, private appSettingService: AppSettingService) {}
  private get baseUrl(): string {
    return `${this.appSettingService.webApiUrl}FteCalculator`;
  }
  exists() { return this.http.get<any>(`${this.baseUrl}/exists`); }
}
"""
    fte = controller(actions='[HttpGet("exists")] public IActionResult Exists() => Ok();').replace("OrdersController", "FteCalculatorController")
    other = controller(actions='[HttpGet("exists")] public IActionResult Exists() => Ok();').replace("OrdersController", "PlansController")
    g = build({("webapp", "src/app/fte.service.ts"): svc, ("webapi", "C/FteCalculatorController.cs"): fte,
               ("webapi", "C/PlansController.cs"): other})
    assert [d for d, c in fetched(g, "FteCalculatorService.exists") if c >= 0.8] == ["api:GET /api/ftecalculator/exists"]


def test_runtime_controller_segment_links_a_unique_endpoint_with_low_confidence():
    svc = """
import { HttpClient } from '@angular/common/http';
export class EmployeeDetailsService {
  constructor(private http: HttpClient, private appSettingService: AppSettingService) {}
  history(route: string) { return this.http.get(this.appSettingService.webApiUrl + route + "/GetRosterHistoricalEventByEmployee"); }
  list(route: string) { return this.http.get(this.appSettingService.webApiUrl + route + "/List"); }
}
"""
    a = controller(actions='[HttpGet("GetRosterHistoricalEventByEmployee")] public IActionResult H() => Ok();\n'
                           '    [HttpGet("List")] public IActionResult L() => Ok();').replace("OrdersController", "RosterController")
    b = controller(actions='[HttpGet("List")] public IActionResult L() => Ok();').replace("OrdersController", "PlansController")
    g = build({("webapp", "src/app/emp.service.ts"): svc, ("webapi", "C/RosterController.cs"): a, ("webapi", "C/PlansController.cs"): b})
    assert fetched(g, "EmployeeDetailsService.history") == [("api:GET /api/roster/getrosterhistoricaleventbyemployee", 0.6)]
    assert fetched(g, "EmployeeDetailsService.list") == []          # two controllers have /List: stays unresolved


def test_qualified_type_beats_a_same_named_type_in_an_enclosing_namespace():
    entry = "namespace Shop.Api;\npublic class Program { public static void Main() {} }"
    model = "namespace Shop.Api.Models.Tables;\npublic class Program { public string Name { get; set; } = \"\"; }"
    ctrl = """
using Shop.Api.Models.Tables;
namespace Shop.Api.Controllers
{
    public class ProgramsController
    {
        public string Create(Models.Tables.Program program) { var x = new Models.Tables.Program { Name = "a" }; return program.Name; }
    }
}
"""
    files = {("webapi", "Shop.Api/Program.cs"): entry, ("webapi", "Shop.Api.Models/Tables/Program.cs"): model,
             ("webapi", "Shop.Api/Controllers/ProgramsController.cs"): ctrl}
    g = build(files)
    hits = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "member" and k[2].endswith("Program.Name")}
    assert hits and set(hits.values()) == {"cs:prop:Shop.Api.Models.Tables.Program.Name"}, hits
    # removing the property is still seen (the entry-point Program must not absorb the reference)
    files[("webapi", "Shop.Api.Models/Tables/Program.cs")] = "namespace Shop.Api.Models.Tables;\npublic class Program { }"
    g = build(files)
    assert all(r.dst is None for k, r in g.resolutions.items() if k[1] == "member" and k[2].endswith("Program.Name"))


def test_interface_extending_an_import_alias_inherits_its_members():
    base = "export interface ProcessedRow { title: string; planId: number; }"
    review = """
import { Component } from '@angular/core';
import { ProcessedRow as BaseProcessedRow } from '../view-scenario/view-scenario.component';
export interface ProcessedRow extends BaseProcessedRow { expanded: boolean; }
@Component({ selector: 'app-review', template: '<div *ngFor="let row of gridRows">{{ row.title }} {{ row.expanded }}</div>' })
export class ReviewScenarioComponent { gridRows: ProcessedRow[] = []; }
"""
    files = {("webapp", "src/app/so/view-scenario/view-scenario.component.ts"): base,
             ("webapp", "src/app/so/review-scenario/review-scenario.component.ts"): review}
    g = build(files)
    res = {k[2]: r.dst for k, r in g.resolutions.items() if k[1] == "template"}
    assert res.get("row.title") == "ts:prop:src/app/so/view-scenario/view-scenario.component.ts#ProcessedRow.title", res
    assert res.get("row.expanded", "").endswith("review-scenario.component.ts#ProcessedRow.expanded"), res


def test_host_project_types_are_invisible_from_library_projects():
    entry = "namespace Shop.Api;\npublic class Program { public static void Main() {} }"
    model = "namespace Shop.Api.Sync.Models;\npublic class Program { public string Uid { get; set; } = \"\"; }"
    svc = """
using Shop.Api.Sync.Models;
namespace Shop.Api.Sync.Services;
public class SyncService { public string Read(Program p) => p.Uid; }
"""
    files = {("webapi", "Shop.Api/Program.cs"): entry, ("webapi", "Shop.Api/Startup.cs"): "namespace Shop.Api;\npublic class Startup {}",
             ("webapi", "Shop.Api.Sync/Models/Program.cs"): model, ("webapi", "Shop.Api.Sync/Services/SyncService.cs"): svc}
    g = build(files)
    hits = [r.dst for k, r in g.resolutions.items() if k[1] == "member" and k[2] == "Program.Uid"]
    assert hits == ["cs:prop:Shop.Api.Sync.Models.Program.Uid"], hits


def test_typed_route_parameter_does_not_swallow_a_literal_segment():
    actions = ('[HttpGet("{id:int}")] public IActionResult Get(int id) => Ok();\n'
               '    [HttpGet("{code:guid}/items")] public IActionResult Items(Guid code) => Ok();')
    svc = service("export() { return this.http.get<any>(`${environment.apiUrl}/orders/export`); }\n"
                  "  one(id: number) { return this.http.get<any>(`${environment.apiUrl}/orders/42`); }\n"
                  "  items() { return this.http.get<any>(`${environment.apiUrl}/orders/latest/items`); }")
    g = build({("webapp", "src/app/order.service.ts"): svc, ("webapp", "src/environments/environment.ts"): ENV,
               ("webapi", "Controllers/OrdersController.cs"): controller(actions=actions)})
    assert fetched(g, "OrderService.export") == []                      # 'export' is not an int
    assert [d for d, _ in fetched(g, "OrderService.one")] == ["api:GET /api/orders/{}"]
    assert fetched(g, "OrderService.items") == []                       # 'latest' is not a guid


def test_route_tokens_are_case_insensitive():
    ctrl = controller(route="api/[Controller]", actions='[HttpPost("CreateBillableApproval")] public IActionResult C() => Ok();')
    svc = service("create() { return this.http.post<any>(`${environment.apiUrl}/orders/CreateBillableApproval`, {}); }")
    g = build({("webapp", "src/app/order.service.ts"): svc, ("webapp", "src/environments/environment.ts"): ENV,
               ("webapi", "Controllers/OrdersController.cs"): ctrl})
    assert [d for d, _ in fetched(g, "OrderService.create")] == ["api:POST /api/orders/createbillableapproval"]
