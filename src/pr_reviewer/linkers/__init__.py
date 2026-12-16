"""Cross-file and cross-layer linking.

Turns indexer `Ref`s into edges, and adds the inferred links that make the graph
span all three code bases:

  Angular template ─reads→ TS model prop ─maps_field→ C# DTO prop
  Angular http call ─fetches→ API endpoint ─handled_by→ controller action
  C# method ─uses→ DbContext.DbSet ─uses→ EF entity ─maps_to→ SQL table / column
  SQL proc / view / inline SQL ─references→ table / column / proc
"""
from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from dataclasses import replace
from typing import Optional

from ..graph.model import (
    ACCEPTS, CALLS, DISPATCHES, FETCHES, IMPLEMENTS, MAPS_FIELD, MAPS_TO, MAPS_TYPE, READS, REFERENCES, RETURNS,
    USES, Edge, KnowledgeGraph, Node, Ref,
)
from ..indexers.base import camel, unwrap_type
from ..indexers.csharp import SCALARS, normalize_route
from ..indexers.sql import column_id, extract_sql_refs, module_id, object_key, table_id

_EDGE_FOR = {"uses": USES, "implements": IMPLEMENTS, "returns": RETURNS, "accepts": ACCEPTS}


def _base_name(base: str) -> str:
    """'Shop.Data.RepositoryBase<Order>' → 'RepositoryBase'."""
    return re.sub(r"<.*$", "", base.strip()).split(".")[-1]


def _project(path: str) -> str:
    """Top-level folder of a file: the .NET project it belongs to (`Shop.Api.Services/X.cs` → `Shop.Api.Services`)."""
    return path.split("/", 1)[0]


def _is_interface_name(name: str) -> bool:
    return len(name) > 1 and name[0] == "I" and name[1].isupper()


class _Ctx:
    """Where a reference is made from, used to tell same-named types apart."""
    __slots__ = ("file", "ns", "usings", "imports", "outer")

    def __init__(self, file: str = "", ns: Optional[str] = None, usings: frozenset = frozenset(),
                 imports: Optional[dict] = None, outer: tuple = ()):
        self.file, self.ns, self.usings, self.imports, self.outer = file, ns, usings, imports or {}, outer


_NO_CTX = _Ctx()
_TYPE_KINDS = {"cs_type", "cs_enum", "ts_model", "ts_class", "ts_enum"}
# DOM properties / framework directives that can be bound on a component element without being its input.
_NON_INPUT_BINDINGS = {
    "hidden", "id", "title", "class", "style", "disabled", "tabindex", "tabIndex", "innerHTML", "innerText",
    "textContent", "ngClass", "ngStyle", "ngIf", "ngForOf", "ngModel", "ngModelOptions", "formControl",
    "formControlName", "formGroup", "formGroupName", "formArrayName", "routerLink", "routerLinkActive", "queryParams",
    "ngTemplateOutlet", "ngTemplateOutletContext", "ngSwitch", "ngSwitchCase", "cdkDrag", "cdkDragData", "matTooltip",
}


def _ns_of(n: Node) -> str:
    return n.attrs.get("ns") or n.attrs.get("namespace") or ""


def _url_path(url: str) -> str:
    return re.sub(r"^[a-z]+://[^/]+", "", url.strip(), flags=re.I).split("?")[0].split("#")[0]


class Linker:
    def __init__(self, graph: KnowledgeGraph, ef_facts: list[dict]):
        self.g = graph
        self.ef = ef_facts
        self.cs_types: dict[str, list[str]] = defaultdict(list)
        self.ts_types: dict[str, list[str]] = defaultdict(list)
        self.members: dict[tuple[str, str, str], list[str]] = defaultdict(list)  # (lang, Type, member) → node ids
        self.members_of: dict[str, dict[str, str]] = defaultdict(dict)  # type id → member name → node id
        self.cs_bases: dict[str, list[str]] = defaultdict(list)  # type name → base names (union over same-named)
        self.type_bases: dict[str, list[str]] = {}  # type id → base names
        self.nested: dict[tuple[str, str], list[str]] = defaultdict(list)  # (outer type, nested type) → node ids
        self.ts_bases: dict[str, list[str]] = defaultdict(list)
        self.ts_bases_id: dict[str, list[str]] = defaultdict(list)
        self.endpoints: list[Node] = []
        self.env: dict[str, list[Node]] = defaultdict(list)
        self.file_imports: dict[str, dict] = {}
        self.file_usings: dict[str, set] = defaultdict(set)
        self.file_ns: dict[str, str] = {}
        self._ctx_cache: dict[str, _Ctx] = {}
        self._comp_input_cache: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
        # Host (executable) projects: a top-level folder with a Program.cs / Startup.cs. Library projects don't
        # reference the host, so its types (e.g. the entry-point `Program`) are invisible from other projects.
        self.host_projects = {_project(n.file) for n in graph.nodes.values()
                              if n.kind == "cs_type" and n.file.rsplit("/", 1)[-1] in ("Program.cs", "Startup.cs")
                              and n.file.count("/") == 1}  # at the project root: `Models/Tables/Program.cs` is an entity
        for n in graph.nodes.values():
            if n.kind in ("cs_type", "cs_enum"):
                self.cs_types[n.name].append(n.id)
                # `RepositoryBase<Order>` → `RepositoryBase`, so members inherited from generic bases resolve.
                bases = [_base_name(b) for b in n.attrs.get("bases", [])]
                self.type_bases[n.id] = bases
                self.cs_bases[n.name].extend(b for b in bases if b not in self.cs_bases[n.name])
                if n.attrs.get("outer"):
                    self.nested[(n.attrs["outer"], n.name)].append(n.id)
                self.file_usings[n.file].update(n.attrs.get("usings") or [])
                self.file_ns.setdefault(n.file, _ns_of(n))
            elif n.kind in ("ts_model", "ts_class", "ts_enum"):
                self.ts_types[n.name].append(n.id)
            elif n.kind == "api_endpoint":
                self.endpoints.append(n)
            elif n.kind == "ts_const":
                self.env[n.name].append(n)
            if n.kind in ("cs_property", "cs_method", "cs_field", "ts_prop", "ts_method"):
                lang = "cs" if n.kind.startswith("cs") else "ts"
                self.members[(lang, n.attrs.get("owner", ""), n.name)].append(n.id)
                parent = graph.parent(n.id)
                if parent is not None and parent.kind in _TYPE_KINDS:
                    self.members_of[parent.id].setdefault(n.name, n.id)
            if n.attrs.get("imports") and n.file not in self.file_imports:
                self.file_imports[n.file] = n.attrs["imports"]
        self.cs_bases = dict(self.cs_bases)
        self.ep_segs: dict[str, list[str]] = {ep.id: self._endpoint_segs(ep) for ep in self.endpoints}
        self.brute = False  # True: score every endpoint (reference behaviour for the endpoint index)
        self._ep_index: Optional[tuple] = None

    # ── reference context ──
    def _ctx(self, node_id: Optional[str]) -> _Ctx:
        if not node_id:
            return _NO_CTX
        hit = self._ctx_cache.get(node_id)
        if hit is not None:
            return hit
        n = self.g.nodes.get(node_id)
        if n is None:
            return _NO_CTX
        file = n.file
        if n.kind == "ng_template":
            comp = next((self.g.nodes.get(e.src) for e in self.g.in_edges(n.id, "renders")), None)
            if comp is not None:
                n, file = comp, comp.file
        # Enclosing type: http call → method → type, endpoint → action → type, member → type.
        t: Optional[Node] = n
        for _ in range(6):
            if t is None or t.kind in _TYPE_KINDS:
                break
            nxt = self.g.parent(t.id)
            if nxt is None:
                via = self.g.in_edges(t.id, CALLS) if t.kind == "http_call" else \
                    self.g.out_edges(t.id, "handled_by") if t.kind == "api_endpoint" else []
                nxt = self.g.nodes.get(via[0].src if t.kind == "http_call" else via[0].dst) if via else None
            t = nxt
        if t is not None and t.kind not in _TYPE_KINDS:
            t = None
        ns, outer = None, ()
        usings = set(self.file_usings.get(file, ()))
        if t is not None and t.kind.startswith("cs"):
            ns = _ns_of(t)
            usings.update(t.attrs.get("usings") or [])
            full = t.attrs.get("full") or ""
            if full and ns and full.startswith(ns + "."):
                outer = tuple(full[len(ns) + 1:].split("."))
            else:
                outer = tuple(x for x in (t.attrs.get("outer"), t.name) if x)
        elif n.id.startswith("cs:") or n.id.startswith("api:"):
            ns = self.file_ns.get(file)
        ctx = _Ctx(file, ns, frozenset(usings), self.file_imports.get(file, {}), outer)
        self._ctx_cache[node_id] = ctx
        return ctx

    def _imported(self, ctx: _Ctx, t: Node) -> float:
        """4 when the file imports `t` from its own module, 3 when through a barrel (a folder `index.ts` that
        re-exports from below it, e.g. `import { Config } from '../..'`), else 0."""
        module = ctx.imports.get(t.name)
        if not module or not t.file:
            return 0
        stem = re.sub(r"\.(ts|tsx|js)$", "", t.file)
        if module.startswith("."):
            target = posixpath.normpath(posixpath.join(posixpath.dirname(ctx.file), module))
            if stem in (target, target + "/index"):
                return 4
            return 3 if stem.startswith(target.rstrip("/") + "/") else 0
        tail = module.split("/", 1)[1] if module.startswith(("@", "~")) and "/" in module else module
        if stem.endswith("/" + tail) or stem.endswith("/" + tail + "/index") or stem == tail:
            return 4
        return 3 if ("/" + tail + "/") in ("/" + stem) else 0

    def _score(self, lang: str, tid: str, ctx: _Ctx) -> float:
        t = self.g.nodes[tid]
        s = 0.0
        if (lang == "cs" and ctx.file and "/" in t.file and _project(t.file) in self.host_projects
                and _project(t.file) != _project(ctx.file)):
            return -1.0  # a host project's type can't be seen from a library project
        if ctx.file and t.file == ctx.file:
            s = 5
        elif lang == "cs":
            tns = _ns_of(t)
            if ctx.ns is not None and tns == ctx.ns:
                s = 4
            elif tns and ctx.ns and ctx.ns.startswith(tns + "."):
                s = 3
            elif tns and tns in ctx.usings:
                s = 2
        else:
            s = self._imported(ctx, t)
        if lang == "cs" and t.attrs.get("outer") and t.attrs["outer"] in ctx.outer:
            s += 0.5
        return s

    def _pick(self, lang: str, ids: list[str], ctx: _Ctx) -> list[str]:
        """Best-ranked candidates (sorted); more than one means ambiguous."""
        ids = sorted(set(i for i in ids if i in self.g.nodes))
        if len(ids) <= 1:
            return ids
        scored = [(self._score(lang, i, ctx), i) for i in ids]
        top = max(sc for sc, _ in scored)
        return [i for sc, i in scored if sc == top]

    def _candidates(self, lang: str, type_name: str) -> list[str]:
        type_name = type_name.replace("global::", "")
        qual, _, short = type_name.rpartition(".")
        ids = (self.cs_types if lang == "cs" else self.ts_types).get(short, [])
        if qual and ids:
            def full(i: str) -> str:
                n = self.g.nodes[i]
                return n.attrs.get("full") or (i.split(":", 2)[2] if i.count(":") >= 2 else i)
            # The written qualifier is a namespace and/or outer-type suffix of the full name, or the full name itself.
            exact = [i for i in ids if full(i) == type_name or full(i).endswith("." + type_name)]
            narrowed = exact or [i for i in ids if self.g.nodes[i].attrs.get("outer") == qual.split(".")[-1]]
            ids = narrowed or ids
        return ids

    # ── lookups ──
    def type_conf(self, lang: str, name: str, ctx: _Ctx = _NO_CTX,
                  exclude: Optional[str] = None) -> tuple[Optional[str], float]:
        tops = self._pick(lang, [c for c in self._candidates(lang, name) if c != exclude], ctx)
        if not tops:
            return None, 1.0
        return tops[0], 1.0 if len(tops) == 1 else 0.5

    def cs_type(self, name: str, ctx: _Ctx = _NO_CTX) -> Optional[str]:
        return self.type_conf("cs", name, ctx)[0]

    def ts_type(self, name: str, ctx: _Ctx = _NO_CTX) -> Optional[str]:
        return self.type_conf("ts", name, ctx)[0]

    def member(self, lang: str, type_name: str, member: str, ctx: _Ctx = _NO_CTX, depth: int = 0) -> Optional[str]:
        return self.member_conf(lang, type_name, member, ctx, depth)[0]

    def member_conf(self, lang: str, type_name: str, member: str, ctx: _Ctx = _NO_CTX,
                    depth: int = 0) -> tuple[Optional[str], float]:
        tids = self._candidates(lang, type_name)
        if not tids:
            hits = sorted(set(self.members.get((lang, type_name.rpartition(".")[2], member), [])))
            return (hits[0], 1.0 if len(hits) == 1 else 0.5) if hits else (None, 1.0)
        tops = self._pick(lang, tids, ctx)
        results = [self._member_in(lang, t, member, depth) for t in tops]
        if len(tops) == 1:
            return results[0], 1.0
        # Ambiguous: only resolve when every candidate has the member, so a member removed from the real type
        # is never silently resolved to a same-named type in another namespace / file.
        if all(results):
            return sorted(results)[0], 0.5
        return None, 0.5

    def _member_in(self, lang: str, tid: str, member: str, depth: int) -> Optional[str]:
        hit = self.members_of.get(tid, {}).get(member)
        if hit or depth > 4:
            return hit
        t = self.g.nodes[tid]
        if lang == "cs":
            nested = self.nested.get((t.name, member), [])
            if nested:
                own = [i for i in nested if i.startswith(tid + ".")
                       or (self.g.nodes[i].attrs.get("full") or "").startswith((t.attrs.get("full") or tid) + ".")]
                return sorted(own or nested)[0]
            if t.kind == "cs_enum" and member in t.attrs.get("values", []):
                return tid
            bases = self.type_bases.get(tid, [])
        else:
            if t.kind == "ts_enum" and member in t.attrs.get("values", []):
                return tid
            bases = self.ts_bases_id.get(tid, [])
        tctx = self._ctx(tid)
        for base in bases:
            # A base never resolves to the type itself (`interface ProcessedRow extends ProcessedRow`, imported).
            others = [c for c in self._candidates(lang, base) if c != tid]
            tops = self._pick(lang, others, tctx) if others else []
            if len(tops) == 1:
                hit = self._member_in(lang, tops[0], member, depth + 1)
            else:
                hit = self.member(lang, base, member, tctx, depth + 1)
            if hit:
                return hit
        return None

    def _base_ids(self, tid: str, depth: int = 0) -> list[str]:
        """Resolved C# base types of a type, nearest first."""
        out: list[str] = []
        if depth > 6:
            return out
        tctx = self._ctx(tid)
        for base in self.type_bases.get(tid, []):
            bid = self.cs_type(base, tctx)
            if bid and bid != tid and bid not in out:
                out.append(bid)
                out.extend(x for x in self._base_ids(bid, depth + 1) if x not in out)
        return out

    def known_type(self, lang: str, name: str) -> bool:
        return bool((self.cs_types if lang == "cs" else self.ts_types).get(name.rpartition(".")[2]))

    def open_type(self, lang: str, name: str, depth: int = 0) -> bool:
        """True when members of this type may come from code outside the graph (an external base class such as
        ControllerBase or DbContext), so a member that is not found cannot be called missing."""
        if lang != "cs" or depth > 6:
            return False
        name = name.rpartition(".")[2]
        for base in self.cs_bases.get(name, []):
            if _is_interface_name(base):
                continue  # interfaces do not add callable members to a class
            if base not in self.cs_types or self.open_type(lang, base, depth + 1):
                return True
        return False

    # ── main ──
    def link(self, refs: list[Ref]) -> None:
        by_kind: dict[str, list[Ref]] = defaultdict(list)
        for r in refs:
            by_kind[r.kind].append(r)
        # A type never extends / implements itself: `interface ProcessedRow extends BaseProcessedRow` where
        # BaseProcessedRow is an import alias of another file's ProcessedRow.
        for r in by_kind["type"]:
            heritage = r.src if r.data.get("edge") == "implements" else None
            dst, conf = self.type_conf("cs", r.target, self._ctx(r.src), heritage)
            self.g.record(r, dst, conf, _EDGE_FOR.get(r.data.get("edge", "uses"), USES))
        for r in by_kind["ts_type"]:
            heritage = r.src if r.data.get("edge") == "implements" else None
            dst, conf = self.type_conf("ts", r.target, self._ctx(r.src), heritage)
            self.g.record(r, dst, conf, _EDGE_FOR.get(r.data.get("edge", "uses"), USES))
            if dst and r.data.get("edge") == "implements":
                owner = self.g.nodes.get(r.src)
                if owner:
                    self.ts_bases[owner.name].append(r.target)
                    self.ts_bases_id[owner.id].append(r.target)
        self._dispatch_edges()
        for r in by_kind["member"]:
            lang = "ts" if r.src.startswith("ts:") else "cs"
            type_name, _, member = r.target.rpartition(".")
            dst, conf = self.member_conf(lang, type_name, member, self._ctx(r.src))
            if dst is None and (not self.known_type(lang, type_name) or self.open_type(lang, type_name)):
                continue  # framework / external type, or a member that may be inherited from one: unknown, not missing
            kind = CALLS if dst and self.g.nodes[dst].kind.endswith("method") else USES
            self.g.record(r, dst, conf, kind)
        for r in by_kind["http"]:
            dst, conf, score = self._match(r.data["verb"], r.data["url"], r.data.get("base"),
                                           bool(r.data.get("absolute")))
            self.g.record(r, dst, conf, FETCHES)
            self._note_match(r.src, dst, score)
        for r in by_kind["tsread"]:
            self._resolve_chain(r, r.data["type"], r.data["path"], self._ctx(r.src))
        for r in by_kind["template"]:
            self._resolve_template(r)
        self._link_inputs(by_kind["input"])
        self._link_sql(by_kind["sql"], by_kind["sql_proc"], by_kind["sqlrefs"], by_kind["sql_table"])
        self._link_ef()
        self._link_api_models()

    # ── C# interface/base dispatch ──
    def _dispatch_edges(self) -> None:
        for tid, bases in self.type_bases.items():
            impls = self.members_of.get(tid)
            if not impls:
                continue
            tctx = self._ctx(tid)
            for base in bases:
                bid = self.cs_type(base, tctx)
                if bid is None or bid == tid:
                    continue
                for member, base_member in self.members_of.get(bid, {}).items():
                    impl = impls.get(member)
                    if impl:
                        self.g.add_edge(Edge(base_member, impl, DISPATCHES))

    # ── Angular → API ──
    def _endpoint_segs(self, ep: Node) -> list[str]:
        route = ep.id.split(" ", 1)[1] if " " in ep.id else ""
        if ep.attrs.get("needs_base_route"):
            inherited = self._inherited_route(ep)
            if inherited is not None:
                route = normalize_route(inherited)
        return [s for s in route.split("/") if s]

    def _inherited_route(self, ep: Node) -> Optional[str]:
        """Route of an action whose controller has no [Route] of its own but inherits one from a base class."""
        if ep.attrs.get("route_unknown"):
            return None
        controller = ep.attrs.get("controller_class") or ep.attrs.get("controller") or ""
        rel = ep.attrs.get("relative_route")
        if rel is None:
            rel = ep.attrs.get("route") or ""
        if rel.startswith(("/", "~/")):
            return rel
        cid = None
        if controller:
            ctx = _Ctx(ep.file, self.file_ns.get(ep.file))
            cid = self.cs_type(controller, ctx) or self.cs_type(controller + "Controller", ctx)
        if cid is None:
            return None
        controller = self.g.nodes[cid].name
        prefix = None
        for tid in [cid] + self._base_ids(cid):
            node = self.g.nodes[tid]
            for key in ("route", "route_prefix", "routes", "route_prefixes"):
                val = node.attrs.get(key)
                if isinstance(val, (list, tuple)):
                    val = next((v for v in val if v), None)
                if val:
                    prefix = val
                    break
            if prefix:
                break
        if not prefix:
            return None
        route = f"{prefix.rstrip('/')}/{rel}" if rel else prefix
        route = re.sub(r"\[controller\]", lambda _: controller.removesuffix("Controller"), route, flags=re.IGNORECASE)
        return re.sub(r"\[action\]", lambda _: ep.attrs.get("action") or "", route, flags=re.IGNORECASE)

    def _base_path(self, base: str) -> Optional[list[str]]:
        """Path segments of a base URL held in an environment constant (`environment.apiUrl` → ['api'])."""
        name, _, prop = base.partition(".")
        if not prop:
            return None
        consts = sorted(self.env.get(name, []), key=lambda n: (
            posixpath.basename(n.file).lower() != "environment.ts",
            {False: 0, None: 1, True: 2}.get(n.attrs.get("production"), 1), n.file))
        for c in consts:
            val = c.attrs.get("string_props", {}).get(prop)
            if val is not None:
                return [s.lower() for s in _url_path(val).split("/") if s]
        return None


    def _match(self, verb: str, url: str, base: Optional[str], absolute: bool) -> tuple[Optional[str], float, float]:
        segs = [s for s in url.split("/") if s]
        base_segs: Optional[list[str]] = None  # known base path → the call's full path is known
        if base:
            base_segs = self._base_path(base)
            if base_segs is not None:
                segs = base_segs + segs
        elif base is None and absolute:
            base_segs = []
        scored: list[tuple[float, int, str]] = []
        dynamic: list[str] = []  # rejected suffix matches where only the controller segment is unknown
        for ep in (self.endpoints if self.brute else self._plausible(verb, segs)):
            if ep.attrs.get("verb") != verb:
                continue
            ep_segs = self.ep_segs.get(ep.id, [])
            m = _route_match(segs, ep_segs)
            if m is None or not _fits_constraints(segs, ep):
                continue
            score, spec, ui_extra, api_extra = m
            if len(segs) != len(ep_segs):
                # A suffix match must not reach a different endpoint through literal prefix segments that the call
                # cannot account for (`/orders/{}` must not match `/api/v2/orders/{}`).
                ok = api_extra == ["api"] or ui_extra == ["api"]
                if base_segs is not None and not api_extra and len(ui_extra) <= len(base_segs):
                    ok = True  # extra leading segments come from the known base URL (gateway / virtual directory)
                if not ok:
                    rest = api_extra[1:] if api_extra[:1] == ["api"] else api_extra
                    if (base_segs is None and not ui_extra and len(rest) == 1 and not re.fullmatch(r"v\d+", rest[0])
                            and any(s != "{}" for s in segs)):
                        dynamic.append(ep.id)
                    continue
            scored.append((score, spec, ep.id))
        if not scored and len(dynamic) == 1 and not self.brute:
            # A same-length, placeholders-only endpoint (score 0.5, never linked itself) still vetoes the dynamic link,
            # exactly as when every endpoint is scored. The index skips those (no literal in common), so check them.
            by_len = self._ep_index[3]
            if any(_route_match(segs, self.ep_segs.get(ep.id, [])) is not None and _fits_constraints(segs, ep)
                   for ep in by_len.get((verb, len(segs)), [])):
                scored.append((0.5, 0, ""))
        if not scored and len(dynamic) == 1:
            # `webApiUrl + route + '/GetRosterHistory'`: the controller segment comes from a runtime value. One endpoint
            # in the whole API ends with this path, so link it, with low confidence (findings are downgraded a level).
            return dynamic[0], 0.6, 0.6
        if not scored:
            return None, 0.0, 0.0
        best = max((sc, sp) for sc, sp, _ in scored)
        if best[0] < 0.6:
            return None, 0.0, 0.0
        tied = sorted(i for sc, sp, i in scored if (sc, sp) == best)
        return tied[0], (best[0] if len(tied) == 1 else 0.5), best[0]

    def _plausible(self, verb: str, segs: list[str]) -> list[Node]:
        """Endpoints that can score >= 0.6 against `segs`: same verb, a compatible last segment and at least one
        literal segment in common (every linkable match has a literal hit). Same result as scanning them all."""
        if self._ep_index is None:
            by_last: dict[tuple[str, str], list[Node]] = defaultdict(list)
            by_verb: dict[str, list[Node]] = defaultdict(list)
            for ep in self.endpoints:
                v, es = ep.attrs.get("verb"), self.ep_segs.get(ep.id, [])
                by_verb[v].append(ep)
                if es:
                    by_last[(v, es[-1])].append(ep)
            lits = {ep.id: frozenset(x for x in self.ep_segs.get(ep.id, []) if x != "{}") for ep in self.endpoints}
            by_len: dict[tuple[str, int], list[Node]] = defaultdict(list)
            for ep in self.endpoints:
                by_len[(ep.attrs.get("verb"), len(self.ep_segs.get(ep.id, [])))].append(ep)
            self._ep_index = (by_verb, by_last, lits, by_len)
        by_verb, by_last, ep_lits, _ = self._ep_index
        if not segs:
            return []
        last = segs[-1]
        if last == "{}" or _is_partial(last):
            pool = by_verb.get(verb, [])
        else:
            pool = by_last.get((verb, last), []) + by_last.get((verb, "{}"), [])
        call_lits = {x for x in segs if x != "{}" and not _is_partial(x)}
        return [ep for ep in pool if not ep_lits[ep.id].isdisjoint(call_lits)]

    def _note_match(self, call_id: str, dst: Optional[str], score: float) -> None:
        node = self.g.nodes.get(call_id)
        if node is None or dst is None:
            return
        # Copy: nodes are shared between the develop and the PR graph built from the same facts.
        self.g.nodes[call_id] = replace(node, attrs={**node.attrs, "matched_endpoint": dst, "match_score": score})

    # ── TS member chains (code + templates) ──
    def _prop_type(self, prop_id: str) -> tuple[str, bool]:
        n = self.g.nodes[prop_id]
        core, coll = n.attrs.get("core_type", ""), n.attrs.get("is_collection", False)
        if not core and n.attrs.get("init_call"):
            t, _, m = n.attrs["init_call"].rpartition(".")
            mid = self.member("ts", t, m, self._ctx(prop_id))
            if mid:
                core, coll = unwrap_type(self.g.nodes[mid].attrs.get("return_type", ""))
        return core, coll

    def _walk_chain(self, type_name: str, path: list[str], ctx: _Ctx = _NO_CTX) -> tuple[list[str], Optional[str]]:
        """Follow props through TS models. Returns (resolved prop ids, failed segment or None)."""
        resolved = []
        cur, coll = type_name, False
        for seg in path:
            if coll or not self.known_type("ts", cur):
                return resolved, None  # left the known model graph (array/string built-ins, framework types)
            pid = self.member("ts", cur, seg, ctx)
            if pid is None:
                return resolved, seg
            if self.g.nodes[pid].kind == "ts_enum":
                return resolved + [pid], None
            ctx = self._ctx(pid)  # the next type name is resolved where this member is declared
            if self.g.nodes[pid].kind == "ts_method":
                resolved.append(pid)
                cur = unwrap_type(self.g.nodes[pid].attrs.get("return_type", ""))[0]
                continue
            resolved.append(pid)
            cur, coll = self._prop_type(pid)
        return resolved, None

    def _resolve_chain(self, r: Ref, type_name: str, path: list[str], ctx: _Ctx = _NO_CTX) -> None:
        if not self.known_type("ts", type_name):
            return
        resolved, failed = self._walk_chain(type_name, path, ctx)
        for pid in resolved:
            self.g.add_edge(Edge(r.src, pid, READS))
        if failed is not None:
            self.g.record(r, None)
        elif resolved:
            self.g.record(r, resolved[-1], 1.0)

    def _resolve_template(self, r: Ref) -> None:
        tnode = self.g.nodes.get(r.src)
        comp_edges = self.g.in_edges(r.src, "renders")
        if tnode is None or not comp_edges:
            return
        comp = self.g.nodes.get(comp_edges[0].src)
        if comp is None:
            return
        base_type, base_prop, ctx = self._template_base(comp.id, r.data["base"], tnode.attrs.get("aliases", {}), 0)
        if base_prop:
            self.g.add_edge(Edge(r.src, base_prop, READS))
        if base_type:
            self._resolve_chain(r, base_type, r.data["path"], ctx)

    def _template_base(self, comp_id: str, base: str, aliases: dict, depth: int) -> tuple[str, Optional[str], _Ctx]:
        """Type of a template identifier: a component member or a template alias."""
        if base in aliases and depth < 4:
            a = aliases[base]
            expr = a["expr"].split("|")[0].strip().replace("()", "").replace("?.", ".").replace("!.", ".")
            parts = [p for p in expr.split(".") if p]
            if not parts:
                return "", None, _NO_CTX
            head, *rest = parts
            t, prop, ctx = self._template_base(comp_id, head, aliases, depth + 1)
            if not t:
                return "", None, _NO_CTX
            if rest:
                resolved, failed = self._walk_chain(t, rest, ctx)
                if failed or not resolved:
                    return "", None, _NO_CTX
                last = resolved[-1]
                return self._prop_type(last)[0], None, self._ctx(last)
            return t, prop, ctx
        pid = self._member_in("ts", comp_id, base, 0)
        if pid is None:
            return "", None, _NO_CTX
        return self._prop_type(pid)[0], pid, self._ctx(pid)

    # ── parent template → child component inputs ──
    def _link_inputs(self, refs: list[Ref]) -> None:
        if not refs:
            return
        by_selector: dict[str, list[str]] = defaultdict(list)
        attr_inputs: set[str] = set()  # inputs of attribute-selector directives may be bound on any element
        for n in self.g.by_kind("ts_class"):
            sels = [x.strip() for x in (n.attrs.get("selector") or "").split(",") if x.strip()]
            for sel in sels:
                if re.fullmatch(r"[a-z][\w-]*", sel):
                    by_selector[sel].append(n.id)
                else:
                    attr_inputs.update(c.attrs.get("input") or c.name for c in self.g.children(n.id)
                                       if c.kind == "ts_prop" or (c.kind == "ts_method" and c.attrs.get("input")))
        for r in refs:
            comps = sorted(set(by_selector.get(r.data.get("selector", ""), [])))
            name = r.data.get("input", "")
            if not comps or not name:
                continue  # an element from a library: its inputs are not in the graph
            hit = None
            for cid in comps:
                hit = self._component_input(cid, name)
                if hit:
                    break
            if hit is None and (name in _NON_INPUT_BINDINGS or name in attr_inputs):
                continue
            self.g.record(r, hit, 1.0, USES)

    def _comp_inputs(self, comp_id: str) -> tuple[dict[str, str], dict[str, str]]:
        """(input name → member id, prop name → prop id) of a component, cached."""
        hit = self._comp_input_cache.get(comp_id)
        if hit is None:
            by_input: dict[str, str] = {}
            by_name: dict[str, str] = {}
            for c in self.g.children(comp_id):
                # Decorated fields and signal inputs are props; `@Input() set rows(v)` is an accessor (ts_method).
                if c.attrs.get("input") and c.kind in ("ts_prop", "ts_method"):
                    by_input.setdefault(c.attrs["input"], c.id)
                if c.kind == "ts_prop" and not c.attrs.get("output"):
                    by_name.setdefault(c.name, c.id)
            hit = self._comp_input_cache[comp_id] = (by_input, by_name)
        return hit

    def _component_input(self, comp_id: str, name: str, depth: int = 0) -> Optional[str]:
        by_input, by_name = self._comp_inputs(comp_id)
        if name in by_input:
            return by_input[name]
        if name in by_name:  # inputs declared in metadata (`inputs: [...]`) or without a recognised decorator
            return by_name[name]
        if depth < 4:
            ctx = self._ctx(comp_id)
            for base in self.ts_bases_id.get(comp_id, []):
                bid = self.ts_type(base, ctx)
                hit = self._component_input(bid, name, depth + 1) if bid else None
                if hit:
                    return hit
        return None

    # ── SQL ──
    def _link_sql(self, sql_refs: list[Ref], proc_refs: list[Ref], module_refs: list[Ref], table_refs: list[Ref]) -> None:
        tables: dict[str, Node] = {}
        cols: dict[str, set[str]] = defaultdict(set)
        for n in self.g.nodes.values():
            if n.kind == "db_table":
                tables[n.id[len("db:table:"):]] = n
            elif n.kind == "db_column":
                cols[n.attrs["table"]].add(n.id.rsplit(".", 1)[1])
        modules = {n.id for n in self.g.nodes.values() if n.kind.startswith("db_") and n.id.startswith("db:object:")}

        def relation(t: str) -> Optional[str]:
            """FROM/JOIN targets can be tables, views or table-valued functions."""
            if t in tables:
                return table_id(t)
            return module_id(t) if module_id(t) in modules else None

        def apply(src: str, refs: dict) -> None:
            for t in refs["tables"]:
                self.g.record(Ref(src, "sql_table", t), relation(t), 1.0, REFERENCES)
            for p in refs["procs"]:
                mid = module_id(p)
                self.g.record(Ref(src, "sql_proc", p), mid if mid in modules else None, 1.0, REFERENCES)
            for alias, col in refs["qualified"]:
                t = refs["aliases"].get(alias)
                if t in tables:
                    cid = column_id(t, col)
                    self.g.record(Ref(src, "sql_column", f"{t}.{col}"), cid if col in cols[t] else None, 1.0, REFERENCES)
            for alias, col in refs.get("qualified_soft", []):
                t = refs["aliases"].get(alias)
                if t in tables and col in cols[t]:     # another database's copy of the table: no "does not exist"
                    self.g.record(Ref(src, "sql_column", f"{t}.{col}"), column_id(t, col), 1.0, REFERENCES)
            # Bare identifiers: per statement group (its real tables), so a name is only matched against the tables
            # of the statements that use it. `low` names might belong to a statement-local relation (temp table,
            # table variable, CTE, TVF) and are linked with reduced confidence. Old facts without groups: whole text.
            groups = refs.get("ident_groups")
            if groups is None:
                groups = [{"tables": refs["tables"], "idents": refs["idents"], "low": []}]
            best: dict[tuple[str, str], float] = {}
            for grp in groups:
                known = [t for t in grp["tables"] if t in tables]
                for names, cap in ((grp["idents"], 1.0), (grp.get("low", []), 0.6)):
                    for ident in names:
                        owners = [t for t in known if ident in cols[t]]
                        for t in owners:
                            c = min(cap, 1.0 if len(owners) == 1 else 0.6)
                            if c > best.get((t, ident), 0.0):
                                best[(t, ident)] = c
            for (t, ident), c in best.items():
                prev = self.g.resolutions.get((src, "sql_column", f"{t}.{ident}"))
                if prev is not None and prev.dst is not None and prev.confidence >= c:
                    continue                       # already linked (e.g. alias.column) at least as confidently
                self.g.record(Ref(src, "sql_column", f"{t}.{ident}"), column_id(t, ident), c, REFERENCES)
            node = self.g.nodes.get(src)
            if node is not None and (refs["inserts"] or refs["star"]):
                # Copy-on-write: nodes are shared between the develop and the PR graph built from the same facts.
                self.g.nodes[src] = replace(node, attrs={
                    **node.attrs,
                    "sql_inserts": {**node.attrs.get("sql_inserts", {}), **refs["inserts"]},
                    "sql_star": sorted(set(node.attrs.get("sql_star", [])) | set(refs["star"]))})

        for r in module_refs:
            apply(r.src, r.data)
        for r in sql_refs:
            apply(r.src, extract_sql_refs(r.target))
        for r in proc_refs:
            mid = module_id(object_key(r.target))
            if mid in modules:
                self.g.record(r, mid, 1.0, REFERENCES)
            elif "." in r.target or re.match(r"^(usp|sp|proc|prc)_?", r.target, re.I):
                self.g.record(r, None)  # looks like a proc name but doesn't exist
        for r in table_refs:
            self.g.record(r, relation(r.target), 1.0, REFERENCES)

    # ── EF Core → tables/columns ──
    def _link_ef(self) -> None:
        dbsets: dict[str, str] = {}
        table_map: dict[str, tuple[str, str]] = {}
        col_map: dict[tuple[str, str], str] = {}
        entities: set[str] = set()
        for ef in self.ef:
            for d in ef.get("dbsets", []):
                dbsets.setdefault(d["entity"], d["prop"])
                entities.add(d["entity"])
            for t in ef.get("tables", []):
                table_map[t["entity"]] = (t["table"], t.get("schema") or "")
            for c in ef.get("columns", []):
                col_map[(c["entity"], c["prop"])] = c["column"]
            entities.update(ef.get("entities", []))
        if not entities:
            return
        db_tables = {n.id for n in self.g.nodes.values() if n.kind == "db_table"}
        db_views = {n.id for n in self.g.nodes.values() if n.kind == "db_view"}
        db_cols = {n.id for n in self.g.nodes.values() if n.kind == "db_column"}
        contexts = {d["entity"]: d.get("context", "") for ef in self.ef for d in ef.get("dbsets", [])}
        for entity in sorted(entities):
            ctx_id = self.cs_type(contexts[entity]) if contexts.get(entity) else None
            eid = self.cs_type(entity, self._ctx(ctx_id))
            if eid is None:
                continue
            table, schema = table_map.get(entity, (dbsets.get(entity, entity), ""))
            tkey = object_key(f"{schema}.{table}" if schema else table)
            tid = table_id(tkey)
            if tid not in db_tables and module_id(tkey) in db_views:
                self.g.record(Ref(eid, "ef_table", tkey), module_id(tkey), 1.0, MAPS_TO)
                continue
            self.g.record(Ref(eid, "ef_table", tkey), tid if tid in db_tables else None, 1.0, MAPS_TO)
            if tid not in db_tables:
                continue
            seen_props: set[str] = set()
            # The entity's own properties first, then the ones inherited from base classes (`Order : BaseEntity`).
            props = [p for tid in [eid] + self._base_ids(eid) for p in self.g.children(tid)]
            for prop in props:
                if prop.kind != "cs_property" or prop.name in seen_props:
                    continue
                seen_props.add(prop.name)
                if prop.attrs.get("not_mapped"):
                    continue
                core = prop.attrs.get("core_type", "").rstrip("?").lower()
                is_enum = any(self.g.nodes[i].kind == "cs_enum" for i in self.cs_types.get(prop.attrs.get("core_type", ""), []))
                if prop.attrs.get("is_collection") or (core not in SCALARS and not is_enum):
                    continue  # navigation property
                col = (col_map.get((entity, prop.name)) or col_map.get((prop.attrs.get("owner", ""), prop.name))
                       or prop.attrs.get("column") or prop.name).lower()
                cid = column_id(tkey, col)
                self.g.record(Ref(prop.id, "ef_column", f"{tkey}.{col}"), cid if cid in db_cols else None, 1.0, MAPS_TO)

    # ── TS models ↔ C# DTOs ──
    def _link_api_models(self) -> None:
        """Pair TS models with the C# DTOs they carry and map their fields.

        A model returned by an http call whose endpoint returns a DTO is paired with exactly that DTO (and, through
        its fields, the nested models with the nested DTOs). Only models with no traced DTO fall back to same-named
        C# types; when several same-named types tie, a field resolves only if every candidate has it, so a field
        removed from the real DTO is never resolved through a namesake in another namespace."""
        traced: dict[str, set[str]] = defaultdict(set)
        for call in self.g.by_kind("http_call"):
            ep = next((e.dst for e in self.g.out_edges(call.id, FETCHES)), None)
            ts_model = next((e.dst for e in self.g.out_edges(call.id, RETURNS)), None)
            if not ep or not ts_model:
                continue
            cs_dto = next((e.dst for e in self.g.out_edges(ep, RETURNS)), None)
            if cs_dto:
                traced[ts_model].add(cs_dto)
        assigned: set[str] = set()
        self._map_groups(traced, assigned)
        # Same-named models are very likely the same contract even without a traced call.
        by_name: dict[str, set[str]] = defaultdict(set)
        for name, ts_ids in self.ts_types.items():
            cs_ids = [c for c in self.cs_types.get(name, []) if self.g.nodes[c].kind == "cs_type"]
            for ts_id in ts_ids:
                if ts_id not in assigned and cs_ids and self.g.nodes[ts_id].kind == "ts_model":
                    by_name[ts_id].update(cs_ids)
        self._map_groups(by_name, assigned)

    def _map_groups(self, groups: dict[str, set[str]], assigned: set[str]) -> None:
        """Map each TS model to its candidate DTO group, then the nested models found through matched fields
        (rounds until no new model appears; a model mapped earlier is never re-mapped)."""
        todo = {ts: cs for ts, cs in groups.items() if ts not in assigned and cs}
        while todo:
            nested: dict[str, set[str]] = defaultdict(set)
            for ts_id in sorted(todo):
                assigned.add(ts_id)
                for tsub, csubs in self._map_model(ts_id, sorted(todo[ts_id])):
                    nested[tsub].update(csubs)
            todo = {ts: cs for ts, cs in nested.items() if ts not in assigned and cs}

    def _cs_props(self, cs_id: str) -> tuple[dict[str, Node], dict[str, Node]]:
        props: dict[str, Node] = {}
        for oid in [cs_id] + self._base_ids(cs_id):
            for p in self.g.children(oid):
                if p.kind == "cs_property":
                    props.setdefault(p.attrs.get("json_name") or camel(p.name), p)
        return props, {k.lower(): v for k, v in props.items()}

    def _map_model(self, ts_id: str, cs_ids: list[str]) -> list[tuple[str, set[str]]]:
        """Map one TS model onto a group of candidate DTOs (normally one). Returns nested (TS model, DTOs) pairs."""
        tie = len(cs_ids) > 1
        for cs_id in cs_ids:
            self.g.add_edge(Edge(ts_id, cs_id, MAPS_TYPE, 0.5 if tie else 1.0))
        props = [self._cs_props(c) for c in cs_ids]
        names = sorted({self.g.nodes[c].name for c in cs_ids})
        label = "/".join(names)
        nested: list[tuple[str, set[str]]] = []
        for tp in self.g.children(ts_id):
            if tp.kind != "ts_prop":
                continue
            hits: list[tuple[Node, float]] = []
            for exact, lower in props:
                target = exact.get(tp.name)
                if target is not None:
                    hits.append((target, 1.0))
                elif tp.name.lower() in lower:
                    hits.append((lower[tp.name.lower()], 0.8))
            ref = Ref(tp.id, "api_field", f"{label}.{tp.name}")
            if len(hits) < len(cs_ids):
                self.g.record(ref, None, 0.5 if tie else 1.0, MAPS_FIELD)
                continue
            conf = min(c for _, c in hits)
            best = sorted(hits, key=lambda h: h[0].id)[0][0]
            self.g.record(ref, best.id, 0.5 if tie else conf, MAPS_FIELD)
            tsub = self.ts_type(tp.attrs.get("core_type", ""), self._ctx(tp.id))
            if not tsub or self.g.nodes[tsub].kind != "ts_model":
                continue
            csubs = {c for c in (self.cs_type(t.attrs.get("core_type", ""), self._ctx(t.id)) for t, _ in hits) if c}
            if csubs:
                nested.append((tsub, csubs))
        return nested


def _is_partial(seg: str) -> bool:
    """`kpidata*`: a literal prefix glued to a runtime value inside one segment."""
    return len(seg) > 1 and seg.endswith("*")


_CONSTRAINT = re.compile(r"^\{\*{0,2}\w+(?::([a-z]+)[^}]*)?\??\}$", re.IGNORECASE)
_FITS = {"int": r"-?\d+", "long": r"-?\d+", "decimal": r"-?\d+(\.\d+)?", "double": r"-?\d+(\.\d+)?",
         "float": r"-?\d+(\.\d+)?", "bool": r"(?i:true|false)", "guid": r"[0-9a-fA-F-]{32,36}",
         "datetime": r"\d[\d\-:T.]*", "alpha": r"[A-Za-z]+"}


def _fits_constraints(ui: list[str], ep: Node) -> bool:
    """A literal URL segment can't fill a typed route parameter it doesn't fit: `GET /api/orders/export` is not
    `[HttpGet("{id:int}")]`. Segments are aligned from the end (the UI's base URL may be shorter or longer)."""
    raw = ep.attrs.get("relative_route") if ep.attrs.get("needs_base_route") else ep.attrs.get("route")
    kinds = []
    for seg in (s for s in (raw or "").split("/") if s):
        m = _CONSTRAINT.match(seg)
        kinds.append((m.group(1) or "").lower() if m else None)
    for i in range(1, min(len(ui), len(kinds)) + 1):
        u, k = ui[-i], kinds[-i]
        if k and k in _FITS and u != "{}" and not _is_partial(u) and not re.fullmatch(_FITS[k], u):
            return False
    return True


def _route_match(ui: list[str], api: list[str]) -> Optional[tuple[float, int, list[str], list[str]]]:
    """(score, specificity, extra leading UI segments, extra leading API segments) or None.

    score: 1.0 same length with a literal hit; 0.5 same length, placeholders only; 0.8 one is a suffix of the
    other (with a literal hit). Specificity ranks equally scored routes: an exact segment (literal == literal,
    placeholder == placeholder) counts 2, a placeholder matching a literal counts 1. A partial segment (`kpidata*`)
    matches a literal starting with its prefix (counts 1) or a placeholder, which caps the score at 0.6.
    """
    weak = False

    def pair(a: str, b: str) -> int:
        nonlocal weak
        if a == b:
            return 2
        for p, o in ((a, b), (b, a)):
            if _is_partial(p):
                if o == "{}":
                    weak = True
                    return 1
                return 1 if not _is_partial(o) and o.startswith(p[:-1]) else 0
        return 1 if a == "{}" or b == "{}" else 0

    def lit_hit(a: str, b: str) -> bool:
        return a == b and a != "{}" and not _is_partial(a)

    if len(ui) == len(api):
        ps = [pair(a, b) for a, b in zip(ui, api)]
        if 0 in ps:
            return None
        hits = any(lit_hit(a, b) for a, b in zip(ui, api))
        score = 1.0 if hits else 0.5
        return (min(score, 0.6) if weak else score), sum(ps), [], []
    short, long_ = (ui, api) if len(ui) < len(api) else (api, ui)
    if not short:
        return None
    extra, tail = long_[:len(long_) - len(short)], long_[len(long_) - len(short):]
    ps = [pair(a, b) for a, b in zip(short, tail)]
    if 0 in ps or not any(lit_hit(a, b) for a, b in zip(short, tail)):
        return None
    return (0.6 if weak else 0.8), sum(ps), (extra if long_ is ui else []), (extra if long_ is api else [])


def _route_score(ui: list[str], api: list[str]) -> float:
    """1.0 exact; 0.8 when one is a suffix of the other (base URL holds '/api'); 0 otherwise."""
    m = _route_match(ui, api)
    return m[0] if m else 0.0


def link_graph(graph: KnowledgeGraph, refs: list[Ref], ef_facts: list[dict]) -> None:
    Linker(graph, ef_facts).link(refs)
