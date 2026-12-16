"""Regression tests for the second linker review: shared-node mutation, traced DTO pairing, fully-qualified C#
types, import aliases in member refs, accessor / aliased inputs, long URL concatenations, partially-literal URL
segments and the endpoint index."""
import random
import time
from types import SimpleNamespace as NS

from pr_reviewer.builder import build_graph, overlay_many
from pr_reviewer.graph.model import KnowledgeGraph, Node, Ref
from pr_reviewer.indexers import index_file
from pr_reviewer.indexers.base import unwrap_type
from pr_reviewer.linkers import Linker, link_graph


def facts_of(files: dict) -> dict:
    return {(role, path): index_file(role, path, src) for (role, path), src in files.items()}


def build(files: dict) -> KnowledgeGraph:
    return build_graph(facts_of(files)).graph


def res(g: KnowledgeGraph, kind: str) -> dict:
    return {(k[0], k[2]): r.dst for k, r in g.resolutions.items() if k[1] == kind}


def change(path, old, new):
    return NS(path=path, old_path=None, status="modified", head_content=new, base_content=old, merged_content=None)


# ── 1. merged nodes are never mutated in place ───────────────────────────────

PART_A = "namespace S { public partial class Order { public int Id {get;set;} } }"
PART_B = "namespace S { [Serializable] public partial class Order { public string Name {get;set;} } }"
PART_B2 = "namespace S { public partial class Order : BaseEntity { public string Name {get;set;} } }"


def test_partial_class_change_in_pr_is_seen_and_develop_graph_untouched():
    facts = facts_of({("webapi", "A.cs"): PART_A, ("webapi", "B.cs"): PART_B})
    snapshot = {k: [(n.sig, dict(n.attrs)) for n in f.nodes] for k, f in facts.items()}
    base = build_graph(facts)
    dev = base.graph.nodes["cs:type:S.Order"]
    dev_sig, dev_bases = dev.sig, list(dev.attrs.get("bases", []))
    pr = overlay_many(base, {"webapi": [change("B.cs", PART_B, PART_B2)]})
    node = pr.graph.nodes["cs:type:S.Order"]
    assert base.graph.nodes["cs:type:S.Order"].sig == dev_sig
    assert base.graph.nodes["cs:type:S.Order"].attrs.get("bases", []) == dev_bases
    assert node.sig != dev_sig
    assert "BaseEntity" in node.attrs.get("bases", [])
    # Rebuilding develop from the same facts gives the same signature; the cached facts are unchanged.
    assert build_graph(facts).graph.nodes["cs:type:S.Order"].sig == dev_sig
    assert {k: [(n.sig, dict(n.attrs)) for n in f.nodes] for k, f in facts.items()} == snapshot


def test_merged_sig_is_order_independent():
    a = Node("x", "cs_type", "X", "webapi", sig="bbb", attrs={"bases": ["B"]})
    b = Node("x", "cs_type", "X", "webapi", sig="aaa", attrs={"bases": ["C"], "extra": 1})
    c = Node("x", "cs_type", "X", "webapi", sig="bbb")
    g1, g2 = KnowledgeGraph(), KnowledgeGraph()
    for n in (a, b, c):
        g1.add_node(n)
    for n in (b, c, a):
        g2.add_node(n)
    assert g1.nodes["x"].sig == g2.nodes["x"].sig == "aaa|bbb"
    assert sorted(g1.nodes["x"].attrs["bases"]) == ["B", "C"] and g1.nodes["x"].attrs["extra"] == 1
    assert a.sig == "bbb" and a.attrs == {"bases": ["B"]} and b.attrs == {"bases": ["C"], "extra": 1}


def test_getter_setter_pair_is_not_reported_as_signature_change():
    from pr_reviewer.analysis.diff import graph_diff
    c = """import {Component} from '@angular/core';
@Component({selector:'app-c', template:'<p></p>'})
export class C { private _v; get visible(){ return this._v; } set visible(v){ this._v=v; } other(){ return 1; } }"""
    c2 = c.replace("return 1;", "return 2;")
    o = "export interface O { a: string; }"
    base = build_graph(facts_of({("webapp", "src/c.ts"): c, ("webapp", "src/o.ts"): o}))
    rel = overlay_many(base, {"webapp": [change("src/o.ts", o, o + "\n")]})
    head = overlay_many(rel, {"webapp": [change("src/c.ts", c, c2)]})
    k = "ts:method:src/c.ts#C.visible"
    assert rel.graph.nodes[k].sig == head.graph.nodes[k].sig == base.graph.nodes[k].sig
    changes = graph_diff(rel.graph, head.graph)
    ids = [x.id for x in (changes.values() if isinstance(changes, dict) else changes)]
    assert k not in ids


def test_sql_link_does_not_mutate_shared_nodes():
    g = KnowledgeGraph()
    src = Node("cs:method:Repo.Save", "cs_method", "Save", "webapi", attrs={"owner": "Repo"})
    g.add_node(src)
    g.add_node(Node("db:table:dbo.orders", "db_table", "orders", "database"))
    g.add_node(Node("db:column:dbo.orders.id", "db_column", "id", "database", attrs={"table": "dbo.orders"}))
    link_graph(g, [Ref(src.id, "sql", "INSERT INTO dbo.Orders (Id) VALUES (1); SELECT * FROM dbo.Orders")], [])
    assert src.attrs == {"owner": "Repo"}
    assert g.nodes[src.id].attrs.get("sql_inserts") or g.nodes[src.id].attrs.get("sql_star")


# ── 2. TS model ↔ C# DTO pairing follows the traced endpoint ─────────────────

DTO_A = "namespace A.Dtos { public class ItemDto { public int Id {get;set;} public string Status {get;set;} } }"
DTO_B = "namespace B.Other { public class ItemDto { public int Id {get;set;} public string Status {get;set;} } }"
ITEMS_CTL = """using A.Dtos; namespace A.Api { [ApiController][Route("api/items")] public class ItemsController : ControllerBase {
 [HttpGet] public ActionResult<ItemDto> Get() => null; } }"""
ITEM_TS = "export interface ItemDto { id: number; status: string; }"
ITEM_SVC = """import {Injectable} from '@angular/core'; import {ItemDto} from './item';
@Injectable() export class S { constructor(private http: HttpClient){} get(){ return this.http.get<ItemDto>('api/items'); } }"""


def _items(dto_a, with_call=True, dto_b=DTO_B):
    files = {("webapi", "Dtos/ItemDto.cs"): dto_a, ("webapi", "Other/ItemDto.cs"): dto_b,
             ("webapi", "ItemsController.cs"): ITEMS_CTL, ("webapp", "src/item.ts"): ITEM_TS}
    if with_call:
        files[("webapp", "src/s.ts")] = ITEM_SVC
    return build(files)


def test_traced_dto_is_the_only_pairing():
    g = _items(DTO_A)
    fields = {k[0]: v for k, v in res(g, "api_field").items()}
    assert fields["ts:prop:src/item.ts#ItemDto.status"] == "cs:prop:A.Dtos.ItemDto.Status"
    assert [(e.src, e.dst) for e in g.edges() if e.kind == "maps_type"] == \
        [("ts:type:src/item.ts#ItemDto", "cs:type:A.Dtos.ItemDto")]
    g = _items(DTO_A.replace(" public string Status {get;set;}", ""))
    fields = {k[0]: v for k, v in res(g, "api_field").items()}
    assert fields["ts:prop:src/item.ts#ItemDto.status"] is None


def test_untraced_same_named_dtos_resolve_only_fields_all_have():
    g = _items(DTO_A, with_call=False)
    fields = {k[0]: (v, g.resolutions[(k[0], "api_field", k[1])].confidence) for k, v in res(g, "api_field").items()}
    assert fields["ts:prop:src/item.ts#ItemDto.status"][0] in ("cs:prop:A.Dtos.ItemDto.Status",
                                                               "cs:prop:B.Other.ItemDto.Status")
    assert fields["ts:prop:src/item.ts#ItemDto.status"][1] <= 0.5
    g = _items(DTO_A.replace(" public string Status {get;set;}", ""), with_call=False)
    fields = {k[0]: v for k, v in res(g, "api_field").items()}
    assert fields["ts:prop:src/item.ts#ItemDto.status"] is None
    assert fields["ts:prop:src/item.ts#ItemDto.id"] is not None


# ── 3. fully-qualified / global:: C# types ───────────────────────────────────

def test_fully_qualified_and_global_types_resolve_members():
    assert unwrap_type("global::Shop.Models.Tables.Program") == ("Program", False)
    p1 = "namespace Shop { public class Program { public static void Main(){} } }"
    p2 = "namespace Shop.Models.Tables { public class Program { public string Name {get;set;} } }"
    use = """namespace Shop.Services { public class Svc {
  public string A(Shop.Models.Tables.Program p) { return p.Name; }
  public string B(global::Shop.Models.Tables.Program p) { return p.Name; } } }"""
    files = {("webapi", "P1.cs"): p1, ("webapi", "P2.cs"): p2, ("webapi", "S.cs"): use}
    got = {k[0]: v for k, v in res(build(files), "member").items()}
    assert got == {"cs:method:Shop.Services.Svc.A": "cs:prop:Shop.Models.Tables.Program.Name",
                   "cs:method:Shop.Services.Svc.B": "cs:prop:Shop.Models.Tables.Program.Name"}
    files[("webapi", "P2.cs")] = p2.replace("Name", "Title")
    got = {k[0]: v for k, v in res(build(files), "member").items()}
    assert got == {"cs:method:Shop.Services.Svc.A": None, "cs:method:Shop.Services.Svc.B": None}


# ── 4. import aliases ────────────────────────────────────────────────────────

def test_member_refs_through_an_import_alias():
    svc = """import {Injectable} from '@angular/core';
@Injectable() export class OrderService { load(){ return 1; } }"""
    user = """import {Component} from '@angular/core'; import { OrderService as Svc } from './svc';
@Component({selector:'app-u', template:'<p></p>'}) export class U { constructor(private s: Svc){} go(){ return this.s.load(); } }"""
    g = build({("webapp", "src/svc.ts"): svc, ("webapp", "src/u.ts"): user})
    assert "ts:method:src/svc.ts#OrderService.load" in [e.dst for e in g.out_edges("ts:method:src/u.ts#U.go")]


def test_interface_extending_its_aliased_namesake_gets_an_implements_edge():
    base = """export interface ProcessedRow { a: string; }"""
    rev = """import { ProcessedRow as BaseProcessedRow } from '../v/v.component';
export interface ProcessedRow extends BaseProcessedRow { b: string; }"""
    g = build({("webapp", "src/v/v.component.ts"): base, ("webapp", "src/r/r.component.ts"): rev})
    assert ("ts:type:src/v/v.component.ts#ProcessedRow", "implements") in \
        [(e.dst, e.kind) for e in g.out_edges("ts:type:src/r/r.component.ts#ProcessedRow")]


# ── 5. accessor / aliased inputs ─────────────────────────────────────────────

def test_accessor_and_aliased_inputs_are_bindable():
    child = """import {Component,Input,input} from '@angular/core';
@Component({selector:'app-c', template:'<p></p>'})
export class C { private _v; @Input() get visible(){ return this._v; } set visible(v){ this._v=v; }
  @Input() set rows(r){ } @Input({alias:'item', required: true}) value: string; @Input({required: true}) req: string;
  sig = input(0, { alias: 'count' }); }"""
    parent = """import {Component} from '@angular/core';
@Component({selector:'app-p', template:'<app-c [visible]="1" [rows]="2" [item]="3" [req]="4" [count]="5"></app-c>'})
export class P {}"""
    files = {("webapp", "src/c.ts"): child, ("webapp", "src/p.ts"): parent}
    got = {k[1]: v for k, v in res(build(files), "input").items()}
    assert got == {"app-c.visible": "ts:method:src/c.ts#C.visible", "app-c.rows": "ts:method:src/c.ts#C.rows",
                   "app-c.item": "ts:prop:src/c.ts#C.value", "app-c.req": "ts:prop:src/c.ts#C.req",
                   "app-c.count": "ts:prop:src/c.ts#C.sig"}
    files[("webapp", "src/c.ts")] = child.replace("set rows(r)", "set lines(r)")
    got = {k[1]: v for k, v in res(build(files), "input").items()}
    assert got["app-c.rows"] is None


# ── 6 / 7. URL building ──────────────────────────────────────────────────────

URL_SVC = """import {Injectable} from '@angular/core';
@Injectable() export class S { constructor(private http: HttpClient, private cfg: Cfg){}
 h(type, a, b){ return this.http.get(this.cfg.webApiUrl + "App/GetHierarchy?type=" + type + "&a=" + a + "&b=" + b + "&c=" + a); }
 k(type){ return this.http.get(this.cfg.webApiUrl + "Dash/KpiData" + type); } }"""


def _urls(src):
    return {n.attrs["method"]: n.attrs["url"] for n in index_file("webapp", "s.ts", src).nodes if n.kind == "http_call"}


def test_long_concatenation_keeps_its_literal_path():
    assert _urls(URL_SVC)["S.h"] == "/app/gethierarchy"


def test_partially_literal_segment_never_links_confidently_to_a_placeholder():
    assert _urls(URL_SVC)["S.k"] == "/dash/kpidata*"
    ctl = """namespace Shop.Api { [ApiController][Route("api/Dash")] public class DashController : ControllerBase {
 [HttpGet("{id}")] public ActionResult Get(int id) => null; %s } }"""
    g = build({("webapp", "src/s.ts"): URL_SVC, ("webapi", "DashController.cs"): ctl % ""})
    call = next(n for n in g.by_kind("http_call") if n.attrs["method"] == "S.k")
    edges = [(e.dst, e.confidence) for e in g.out_edges(call.id, "fetches")]
    assert all(c <= 0.6 for _, c in edges)
    g = build({("webapp", "src/s.ts"): URL_SVC,
               ("webapi", "DashController.cs"): ctl % '[HttpGet("KpiDataByType")] public ActionResult K() => null;'})
    call = next(n for n in g.by_kind("http_call") if n.attrs["method"] == "S.k")
    assert [e.dst for e in g.out_edges(call.id, "fetches")] == ["api:GET /api/dash/kpidatabytype"]


# ── 8. endpoint index gives the brute-force result ───────────────────────────

def test_indexed_endpoint_match_equals_brute_force():
    rnd = random.Random(7)
    words = ["api", "orders", "items", "customers", "dash", "kpidata", "kpidatabytype", "v2", "get", "list", "all"]
    g = KnowledgeGraph()
    for i in range(220):
        segs = [rnd.choice(words + ["{}", "{}"]) for _ in range(rnd.randint(1, 5))]
        verb = rnd.choice(["GET", "POST"])
        g.add_node(Node(f"api:{verb} /{'/'.join(segs)}", "api_endpoint", "e", "webapi", attrs={"verb": verb}))
    g.add_node(Node("ts:const:src/environments/environment.ts#environment", "ts_const", "environment", "webapp",
                    "src/environments/environment.ts", attrs={"string_props": {"apiUrl": "https://h/api"}}))
    lk = Linker(g, [])
    calls = []
    for i in range(220):
        segs = [rnd.choice(words + ["{}", "kpi*", "or*"]) for _ in range(rnd.randint(1, 5))]
        base = rnd.choice([None, None, "environment.apiUrl", "this.cfg.url", ""])
        calls.append((rnd.choice(["GET", "POST"]), "/" + "/".join(segs), base, rnd.random() < 0.2))
    t = time.time()
    indexed = [lk._match(*c) for c in calls]
    t_idx = time.time() - t
    lk.brute = True
    brute = [lk._match(*c) for c in calls]
    assert indexed == brute
    assert sum(1 for r in indexed if r[0]) > 20  # the synthetic set really exercises matching
    assert t_idx < 5


# ── real-repo finding: an entity file named Program.cs does not make a library a host project ───────────────

def test_nested_program_cs_does_not_make_a_library_project_a_host():
    entry = "namespace Shop.Api;\npublic class Program { public static void Main() {} }"
    table = "namespace Shop.Models.Tables;\npublic class Program { public string Name { get; set; } }"
    header = "namespace Shop.Models.Tables;\npublic class Header { public string Ast { get; set; } }"
    other = "namespace Shop.Calc.Entities;\npublic class Header { public int Id { get; set; } }"
    svc = """using Shop.Models.Tables;
namespace Shop.Calc.Providers;
public class OutputProvider { public string Read(Header h) => h.Ast; }"""
    files = {("webapi", "Shop.Api/Program.cs"): entry, ("webapi", "Shop.Models/Tables/Program.cs"): table,
             ("webapi", "Shop.Models/Tables/Header.cs"): header, ("webapi", "Shop.Calc/Entities/Header.cs"): other,
             ("webapi", "Shop.Calc/Providers/OutputProvider.cs"): svc}
    got = {k[1]: v for k, v in res(build(files), "member").items()}
    assert got == {"Header.Ast": "cs:prop:Shop.Models.Tables.Header.Ast"}
