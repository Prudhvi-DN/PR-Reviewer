"""Angular indexer: TypeScript (tree-sitter) + component templates (regex scanner).

Extracts components/services/models, HttpClient calls with their URL patterns,
service-to-service calls, typed member reads in code, and field reads in
templates (`{{ order.status }}`, `*ngFor="let o of orders"`, `@for`, `| async as x`).
"""
from __future__ import annotations

import posixpath
import re
from typing import Optional

from tree_sitter import Node as TSNode

from ..config import WEBAPP
from ..graph.model import CALLS, CONTAINS, RENDERS, Edge, FileFacts, Node, Ref
from .base import body_hash, end_line, is_test_path, line, sig_hash, text, ts_parser, unwrap_type, walk

# Browser / framework types whose members the graph cannot know; reads on them are never reported as missing.
EXTERNAL_TS_TYPES = {
    "Event", "MouseEvent", "KeyboardEvent", "FocusEvent", "DragEvent", "TouchEvent", "WheelEvent", "InputEvent",
    "CustomEvent", "ClipboardEvent", "PointerEvent", "UIEvent", "HTMLElement", "HTMLInputElement", "HTMLSelectElement",
    "HTMLTextAreaElement", "HTMLDivElement", "HTMLCanvasElement", "HTMLTableElement", "Element", "Node", "Document",
    "Window", "File", "FileList", "Blob", "FormData", "ElementRef", "QueryList", "AbstractControl", "FormControl",
    "FormGroup", "FormArray", "NgForm", "Date", "Map", "Set", "Array", "Promise", "Observable", "Subject",
    "BehaviorSubject", "String", "Number", "Boolean", "Object", "JSON", "Math", "RegExp", "Error", "Response", "Request",
    "HttpResponse", "HttpErrorResponse", "HttpEvent", "SimpleChanges", "ChangeDetectorRef", "Router", "ActivatedRoute",
}

HTTP_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "delete": "DELETE", "patch": "PATCH"}
NG_DECORATORS = {"Component", "Injectable", "Directive", "Pipe", "NgModule"}
_INIT_GENERIC = re.compile(
    r"^(?:signal|input(?:\.required)?|model(?:\.required)?|computed|new\s+(?:Behavior|Replay)?Subject|toSignal)\s*<(.+)>\s*\(",
    re.S)
_SIGNAL_INPUT = re.compile(r"^(?:input|model)(?:\.required)?\s*(?:<.*>)?\s*\(", re.S)
_INJECT_HTTP = re.compile(r"^inject\s*\(\s*HttpClient\s*\)$")
_INJECT = re.compile(r"^inject\s*\(\s*(\w+)")


def model_id(path: str, name: str) -> str:
    return f"ts:type:{path}#{name}"


def template_id(path: str, cls: Optional[str] = None) -> str:
    return f"ng:template:{path}" + (f"#{cls}" if cls else "")


def index_angular(path: str, source: str) -> FileFacts:
    if path.lower().endswith(".html"):
        return index_template_file(path, source)
    facts = FileFacts(repo=WEBAPP, path=path)
    tree = ts_parser("typescript").parse(source.encode("utf-8"))
    test_file = is_test_path(path)
    imports = _imports(tree.root_node)
    for decl in walk(tree.root_node, {"class_declaration", "abstract_class_declaration", "interface_declaration",
                                      "type_alias_declaration", "enum_declaration", "function_declaration",
                                      "lexical_declaration"},
                     stop={"class_body", "statement_block", "arrow_function", "function_expression"}):
        if decl.type in ("class_declaration", "abstract_class_declaration"):
            _index_class(decl, facts, test_file)
        elif decl.type in ("interface_declaration", "type_alias_declaration"):
            _index_model(decl, facts)
        elif decl.type == "function_declaration":
            _index_function(decl, text(decl.child_by_field_name("name")), decl, facts)
        elif decl.type == "lexical_declaration":
            for d in decl.named_children:
                if d.type != "variable_declarator":
                    continue
                value = d.child_by_field_name("value")
                dname = text(d.child_by_field_name("name"))
                if value is not None and value.type in ("arrow_function", "function_expression", "function"):
                    _index_function(d, dname, value, facts)
                elif value is not None and value.type == "object" and _is_env_file(path):
                    _index_env_const(d, dname, value, facts)
        else:
            name = text(decl.child_by_field_name("name"))
            values = [text(m.child_by_field_name("name") or m) for m in (decl.child_by_field_name("body") or decl).named_children]
            facts.nodes.append(Node(model_id(path, name), "ts_enum", name, WEBAPP, path, line(decl), end_line(decl),
                                    sig_hash(values), {"values": values}))
    aliases = _import_aliases(tree.root_node)
    if aliases:
        # `import { ProcessedRow as BaseProcessedRow }`: types are linked by their exported name.
        rx = re.compile(r"\b(" + "|".join(map(re.escape, aliases)) + r")\b")
        swap = lambda s: rx.sub(lambda m: aliases[m.group(1)], s) if isinstance(s, str) else s  # noqa: E731

        def swap_head(dotted: str) -> str:
            """Only the leading type name of `Type.member` / `Type.a.b` (members keep their own names)."""
            head, dot, rest = dotted.partition(".")
            return aliases.get(head, head) + dot + rest

        for r in facts.refs:
            if r.kind == "ts_type":
                r.target = swap(r.target)
            elif r.kind == "member":
                # `this.s.load()` with `s: Svc` (`OrderService as Svc`) → member OrderService.load
                t, _, m = r.target.rpartition(".")
                if t:
                    r.target = f"{swap(t)}.{m}"
            elif r.kind == "tsread":
                r.target = swap_head(r.target)
            if "type" in r.data:
                r.data["type"] = swap(r.data["type"])
        for n in facts.nodes:
            for k in ("type", "core_type", "return_type"):
                if k in n.attrs:
                    n.attrs[k] = swap(n.attrs[k])
            if n.attrs.get("init_call"):
                n.attrs["init_call"] = swap_head(n.attrs["init_call"])
            if isinstance(n.attrs.get("params"), dict):
                n.attrs["params"] = {p: swap(t) for p, t in n.attrs["params"].items()}
        imports = {**imports, **{orig: imports[local] for local, orig in aliases.items() if local in imports}}
    if imports:
        # File-level imports, so the linker can tell same-named types in different files apart.
        for n in facts.nodes:
            if n.kind in ("ts_class", "ts_model", "ts_enum", "ts_method"):
                n.attrs["imports"] = imports
    return facts


def _imports(root: TSNode) -> dict[str, str]:
    """`import { A, B as C } from './x'` → {'A': './x', 'C': './x'}."""
    out: dict[str, str] = {}
    for imp in root.named_children:
        if imp.type != "import_statement":
            continue
        src = next((c for c in imp.named_children if c.type == "string"), None)
        module = _string_of(src)
        if not module:
            continue
        for spec in walk(imp, {"import_specifier", "namespace_import", "identifier"}):
            if spec.type == "import_specifier":
                ids = [c for c in spec.named_children if c.type == "identifier"]
                if ids:
                    out[text(ids[-1])] = module
            elif spec.type == "identifier" and spec.parent is not None and spec.parent.type == "import_clause":
                out[text(spec)] = module  # default import
    return out


def _import_aliases(root: TSNode) -> dict[str, str]:
    """`import { A as B } from './x'` → {'B': 'A'} (named imports renamed locally)."""
    out: dict[str, str] = {}
    for imp in root.named_children:
        if imp.type == "import_statement":
            for spec in walk(imp, {"import_specifier"}):
                ids = [text(c) for c in spec.named_children if c.type == "identifier"]
                if len(ids) == 2 and ids[0] != ids[1]:
                    out[ids[1]] = ids[0]
    return out


def _is_env_file(path: str) -> bool:
    return posixpath.basename(path).lower().startswith("environment")


def _index_env_const(decl: TSNode, name: str, obj: TSNode, facts: FileFacts) -> None:
    """`export const environment = { apiUrl: 'https://host/api' }` → string props, so URLs built from
    `environment.apiUrl` can include the base path."""
    props: dict[str, str] = {}
    production = None

    def collect(o: TSNode, prefix: str, depth: int) -> None:
        nonlocal production
        for pair in o.named_children:
            if pair.type != "pair":
                continue
            key = text(pair.child_by_field_name("key")).strip("'\"")
            val = pair.child_by_field_name("value")
            if val is None:
                continue
            if val.type in ("string", "template_string") and not any(
                    c.type == "template_substitution" for c in val.named_children):
                props[prefix + key] = _string_of(val)
            elif val.type in ("true", "false") and key == "production" and not prefix:
                production = val.type == "true"
            elif val.type == "object" and depth < 3:
                collect(val, f"{prefix}{key}.", depth + 1)

    collect(obj, "", 0)
    if not props:
        return
    facts.nodes.append(Node(f"ts:const:{facts.path}#{name}", "ts_const", name, WEBAPP, facts.path, line(decl),
                            end_line(decl), sig_hash(sorted(props.items()), production),
                            {"string_props": props, "production": production, "env_file": True}))


# ── models (interfaces / type aliases) ───────────────────────────────────────

def _index_model(decl: TSNode, facts: FileFacts) -> None:
    name = text(decl.child_by_field_name("name"))
    body = decl.child_by_field_name("body") or decl.child_by_field_name("value")
    if not name or body is None or body.type not in ("interface_body", "object_type"):
        return
    mid = model_id(facts.path, name)
    props = []
    for p in body.named_children:
        if p.type != "property_signature":
            continue
        pname = text(p.child_by_field_name("name")).strip("'\"")
        ptype = text(p.child_by_field_name("type")).lstrip(":").strip()
        optional = "?" in text(p).split(":")[0]
        props.append((pname, ptype, optional))
        _add_prop(facts, mid, name, pname, ptype, optional, p)
    extends = [text(c) for c in decl.named_children if c.type in ("extends_type_clause", "extends_clause")]
    facts.nodes.append(Node(mid, "ts_model", name, WEBAPP, facts.path, line(decl), end_line(decl),
                            sig_hash(extends), {"extends": extends, "model_kind": "interface"}))
    for ext in extends:
        for t in re.findall(r"\b([A-Z]\w*)", ext.replace("extends", "")):
            facts.refs.append(Ref(mid, "ts_type", t, {"edge": "implements"}))


def _add_prop(facts: FileFacts, owner_id: str, owner: str, pname: str, ptype: str, optional: bool,
              node: TSNode, extra: Optional[dict] = None) -> str:
    pid = f"{owner_id.replace('ts:type:', 'ts:prop:')}.{pname}"
    core, is_coll = unwrap_type(ptype)
    facts.nodes.append(Node(pid, "ts_prop", pname, WEBAPP, facts.path, line(node), end_line(node),
                            sig_hash(ptype, optional),
                            {"type": ptype, "core_type": core, "is_collection": is_coll, "optional": optional,
                             "owner": owner, **(extra or {})}))
    facts.edges.append(Edge(owner_id, pid, CONTAINS))
    if core[:1].isupper():
        facts.refs.append(Ref(pid, "ts_type", core, {"edge": "uses"}))
    return pid


# ── classes (components, services, model classes) ────────────────────────────

def _decorators(decl: TSNode) -> list[TSNode]:
    decs = [c for c in decl.named_children if c.type == "decorator"]
    parent = decl.parent
    if parent is not None and parent.type == "export_statement":
        decs += [c for c in parent.named_children if c.type == "decorator"]
    return decs


def _decorator_meta(dec: TSNode) -> tuple[str, dict[str, TSNode]]:
    call = next((c for c in dec.named_children if c.type == "call_expression"), None)
    if call is None:
        return text(dec).lstrip("@"), {}
    name = text(call.child_by_field_name("function"))
    meta: dict[str, TSNode] = {}
    args = call.child_by_field_name("arguments")
    obj = next((c for c in args.named_children if c.type == "object"), None) if args is not None else None
    if obj is not None:
        for pair in obj.named_children:
            if pair.type == "pair":
                meta[text(pair.child_by_field_name("key")).strip("'\"")] = pair.child_by_field_name("value")
    return name, meta


def _string_of(node: Optional[TSNode]) -> str:
    if node is None:
        return ""
    if node.type in ("string", "template_string"):
        return "".join(text(c) for c in node.named_children if c.type == "string_fragment")
    return ""


class _ClassCtx:
    def __init__(self, cid: str, name: str):
        self.id = cid
        self.name = name
        self.fields: dict[str, str] = {}        # name → type text
        self.inits: dict[str, TSNode] = {}      # name → initializer node
        self.init_calls: dict[str, str] = {}    # name → "Type.method" whose return type is the field type


def _index_class(decl: TSNode, facts: FileFacts, test_file: bool) -> None:
    name = text(decl.child_by_field_name("name"))
    if not name:
        return
    cid = model_id(facts.path, name)
    decorator, meta = "", {}
    for dec in _decorators(decl):
        dname, dmeta = _decorator_meta(dec)
        if dname in NG_DECORATORS:
            decorator, meta = dname, dmeta
    ctx = _ClassCtx(cid, name)
    body = decl.child_by_field_name("body")
    attrs: dict = {"decorator": decorator, "is_test": test_file}
    if decorator == "Component":
        attrs["selector"] = _string_of(meta.get("selector"))
    heritage = [text(c) for c in decl.named_children if c.type == "class_heritage"]
    facts.nodes.append(Node(cid, "ts_class" if decorator else "ts_model", name, WEBAPP, facts.path,
                            line(decl), end_line(decl), sig_hash(decorator, heritage, attrs.get("selector")),
                            {**attrs, "model_kind": "class"}))
    for h in heritage:
        for t in re.findall(r"\b([A-Z]\w*)", h.replace("implements", "").replace("extends", "")):
            facts.refs.append(Ref(cid, "ts_type", t, {"edge": "implements"}))

    # Templates: external file or inline.
    if decorator == "Component":
        turl = _string_of(meta.get("templateUrl"))
        if turl:
            tpath = posixpath.normpath(posixpath.join(posixpath.dirname(facts.path), turl))
            facts.edges.append(Edge(cid, template_id(tpath), RENDERS))
        elif meta.get("template") is not None:
            tid = template_id(facts.path, name)
            tnode = meta["template"]
            facts.nodes.append(Node(tid, "ng_template", f"{name} (inline template)", WEBAPP, facts.path,
                                    line(tnode), end_line(tnode), body_hash(tnode), {"component": name}))
            facts.edges.append(Edge(cid, tid, RENDERS))
            _template_refs(tid, _string_of(tnode) or text(tnode).strip("`"), facts, line(tnode))

    if body is None:
        return
    # Pass 1: constructor-injected params, then fields, so method bodies can resolve `this.x`.
    for m in body.named_children:
        if m.type == "method_definition" and text(m.child_by_field_name("name")) == "constructor":
            for p in walk(m.child_by_field_name("parameters") or m, {"required_parameter", "optional_parameter"}):
                pname = text(p.child_by_field_name("pattern"))
                ptype = text(p.child_by_field_name("type")).lstrip(":").strip()
                if any(c.type == "accessibility_modifier" for c in p.named_children):
                    ctx.fields[pname] = ptype
    for m in body.named_children:
        if m.type == "public_field_definition":
            fname = text(m.child_by_field_name("name"))
            extra: dict = {}
            for dec in (c for c in m.named_children if c.type == "decorator"):
                dname, _ = _decorator_meta(dec)
                if dname in ("Input", "Output"):
                    extra["input" if dname == "Input" else "output"] = _io_alias(dec) or fname
            ftype = text(m.child_by_field_name("type")).lstrip(":").strip()
            init = m.child_by_field_name("value")
            if not ftype and init is not None:
                ftype = _infer_init_type(init, ctx)
                cm = re.match(r"^this\.(\w+)\.(\w+)\s*\(", text(init).strip())
                if not ftype and cm and cm.group(1) in ctx.fields:
                    ctx.init_calls[fname] = f"{unwrap_type(ctx.fields[cm.group(1)])[0]}.{cm.group(2)}"
            ctx.fields[fname] = ftype
            if init is not None:
                ctx.inits[fname] = init
            if init is not None and _SIGNAL_INPUT.match(text(init).strip()):
                extra["input"] = _signal_alias(init) or fname
            optional = "?" in text(m).split("=")[0].split(":")[0]
            _add_prop(facts, cid, name, fname, ftype, optional, m,
                      {"init_call": ctx.init_calls.get(fname, ""), "class_field": True, **extra})
    # A field without an initializer that is assigned exactly once in the whole class, in the constructor
    # (`this.baseUrl = this.settings.webApiUrl + 'Orders'`), is treated as if initialised there, so URLs built
    # from it keep their literal segments.
    assigned: dict[str, list] = {}
    for a in walk(body, {"assignment_expression"}):
        lhs = a.child_by_field_name("left")
        if lhs is not None and lhs.type == "member_expression" and text(lhs.child_by_field_name("object")) == "this":
            assigned.setdefault(text(lhs.child_by_field_name("property")), []).append(a)
    ctor = next((m for m in body.named_children if m.type == "method_definition"
                 and text(m.child_by_field_name("name")) == "constructor"), None)
    # `get baseUrl() { return `${this.settings.webApiUrl}FteCalculator`; }` – a getter that only returns an expression.
    for m in body.named_children:
        if m.type == "method_definition" and any(c.type == "get" for c in m.children):
            gname, gbody = text(m.child_by_field_name("name")), m.child_by_field_name("body")
            stmts = [s for s in (gbody.named_children if gbody is not None else []) if s.type != "comment"]
            if gname not in ctx.inits and len(stmts) == 1 and stmts[0].type == "return_statement" and stmts[0].named_children:
                ctx.inits[gname] = stmts[0].named_children[0]
    if ctor is not None:
        for fname, nodes in assigned.items():
            a = nodes[0]
            if (len(nodes) == 1 and fname not in ctx.inits and ctor.start_byte <= a.start_byte < ctor.end_byte
                    and a.child_by_field_name("right") is not None):
                ctx.inits[fname] = a.child_by_field_name("right")
    # Pass 2: methods, and arrow functions assigned to fields (`load = (id) => this.http.get(...)`).
    decorators: list[TSNode] = []  # decorators of a method / accessor are its preceding siblings in the class body
    for m in body.named_children:
        if m.type == "decorator":
            decorators.append(m)
            continue
        if m.type == "comment":
            continue
        pending, decorators = decorators, []
        if m.type == "method_definition":
            _index_ts_method(m, ctx, facts, pending)
        elif m.type == "public_field_definition":
            init = m.child_by_field_name("value")
            if init is not None and init.type in ("arrow_function", "function_expression", "function"):
                fname = text(m.child_by_field_name("name"))
                pid = f"{cid.replace('ts:type:', 'ts:prop:')}.{fname}"
                _scan_body(init, pid, f"{cid.replace('ts:type:', 'ts:http:')}.{fname}", fname, _param_types(init),
                           text(init.child_by_field_name("return_type")).lstrip(":").strip(), ctx, facts)


def _io_alias(dec: TSNode) -> str:
    """`@Input('a')` / `@Input({ alias: 'a', required: true })` → 'a'; '' when the decorator gives no alias."""
    call = next((c for c in dec.named_children if c.type == "call_expression"), None)
    args = call.child_by_field_name("arguments") if call is not None else None
    first = args.named_children[0] if args is not None and args.named_children else None
    if first is None:
        return ""
    if first.type == "object":
        for pair in first.named_children:
            if pair.type == "pair" and text(pair.child_by_field_name("key")).strip("'\"") == "alias":
                return _string_of(pair.child_by_field_name("value"))
        return ""
    return _string_of(first)


def _signal_alias(init: TSNode) -> str:
    """`input<T>(x, { alias: 'a' })` → 'a'."""
    m = re.search(r"\balias\s*:\s*['\"]([^'\"]+)['\"]", text(init))
    return m.group(1) if m else ""


def _index_function(decl: TSNode, fname: str, fn: TSNode, facts: FileFacts) -> None:
    """Top-level functions and `const x = (..) => ..` (functional guards, resolvers, interceptors)."""
    if not fname:
        return
    ctx = _ClassCtx(f"ts:type:{facts.path}#", "")
    mid = f"ts:method:{facts.path}#{fname}"
    params = _param_types(fn)
    ret = text(fn.child_by_field_name("return_type")).lstrip(":").strip()
    if not ret and decl.type == "variable_declarator":
        ret = text(decl.child_by_field_name("type")).lstrip(":").strip()
        m = re.match(r"^\w+<(.+)>$", ret)  # ResolveFn<Order> → Order
        ret = m.group(1) if m else ""
    facts.nodes.append(Node(mid, "ts_method", fname, WEBAPP, facts.path, line(decl), end_line(decl),
                            sig_hash(list(params.items()), ret),
                            {"owner": "", "params": params, "return_type": ret,
                             "body": body_hash(fn.child_by_field_name("body"))}))
    _scan_body(fn, mid, f"ts:http:{facts.path}#{fname}", fname, params, ret, ctx, facts)


def _infer_init_type(init: TSNode, ctx: _ClassCtx) -> str:
    t = text(init).strip()
    m = _INJECT.match(t)
    if m:
        return m.group(1)
    m = _INIT_GENERIC.match(t)
    if m:
        return m.group(1)
    # `this.svc.getOrders()` is resolved at link time through the service method's return type.
    return ""


def _param_types(decl: TSNode) -> dict[str, str]:
    out = {}
    for p in walk(decl.child_by_field_name("parameters") or decl, {"required_parameter", "optional_parameter"}):
        out[text(p.child_by_field_name("pattern"))] = text(p.child_by_field_name("type")).lstrip(":").strip()
    return out


def _index_ts_method(decl: TSNode, ctx: _ClassCtx, facts: FileFacts, decorators: Optional[list] = None) -> None:
    mname = text(decl.child_by_field_name("name"))
    mid = f"{ctx.id.replace('ts:type:', 'ts:method:')}.{mname}"
    params = _param_types(decl)
    ret = text(decl.child_by_field_name("return_type")).lstrip(":").strip()
    body = decl.child_by_field_name("body")
    attrs = {"owner": ctx.name, "params": params, "return_type": ret, "body": body_hash(body)}
    if any(c.type in ("get", "set") for c in decl.children):
        # `@Input() set rows(v)` / `@Input() get visible()`: an accessor can be a component input or output.
        for dec in decorators or []:
            dname, _ = _decorator_meta(dec)
            if dname in ("Input", "Output"):
                attrs["input" if dname == "Input" else "output"] = _io_alias(dec) or mname
    facts.nodes.append(Node(mid, "ts_method", mname, WEBAPP, facts.path, line(decl), end_line(decl),
                            sig_hash(list(params.items()), ret), attrs))
    facts.edges.append(Edge(ctx.id, mid, CONTAINS))
    if body is None:
        return
    _scan_body(body, mid, mid.replace("ts:method:", "ts:http:"), mname, params, ret, ctx, facts)


def _local_types(body: TSNode) -> dict[str, str]:
    """`const http = inject(HttpClient)` / `const http: HttpClient = ...` inside a function body."""
    out: dict[str, str] = {}
    for d in walk(body, {"variable_declarator"}):
        name_node = d.child_by_field_name("name")
        if name_node is None or name_node.type != "identifier":
            continue
        t = text(d.child_by_field_name("type")).lstrip(":").strip()
        value = d.child_by_field_name("value")
        if not t and value is not None:
            m = _INJECT.match(text(value).strip())
            t = m.group(1) if m else ""
        if t:
            out[text(name_node)] = t
    return out


def _scan_body(body: TSNode, mid: str, http_prefix: str, mname: str, params: dict[str, str], ret: str,
               ctx: _ClassCtx, facts: FileFacts) -> None:
    """Refs and HTTP calls of one callable body (method, arrow-function field or top-level function)."""
    seen: set[tuple] = set()
    local_types = _local_types(body)

    def add(kind: str, target: str, data: Optional[dict] = None) -> None:
        if (kind, target) not in seen:
            seen.add((kind, target))
            facts.refs.append(Ref(mid, kind, target, data or {}))

    http_seen: dict[tuple[str, str], int] = {}
    for call in walk(body, {"call_expression"}):
        fn = call.child_by_field_name("function")
        if fn is None or fn.type != "member_expression":
            continue
        prop = text(fn.child_by_field_name("property"))
        obj = fn.child_by_field_name("object")
        obj_text = text(obj)
        field = obj_text[5:] if obj_text.startswith("this.") else obj_text
        ftype = ctx.fields.get(field, "") if obj_text.startswith("this.") else (
            params.get(field, "") or local_types.get(field, ""))
        is_http = (ftype.startswith("HttpClient") or (not ftype and field in ("http", "httpClient", "_http"))
                   or bool(_INJECT_HTTP.match(re.sub(r"\s+", "", obj_text))))
        if is_http and prop.lower() in HTTP_VERBS:
            _add_http_call(call, prop, mid, http_prefix, mname, ret, http_seen, ctx, facts)
        elif obj_text == "this":
            if not ctx.name:
                continue
            add("member", f"{ctx.name}.{prop}")
        elif ftype:
            core, is_coll = unwrap_type(ftype)
            if not is_coll and core not in EXTERNAL_TS_TYPES:  # array/DOM members are not members of the item type
                add("member", f"{core}.{prop}")

    # Typed member reads: this.order.status, order.items (param typed `order: OrderDto`).
    for me in walk(body, {"member_expression"}):
        if me.parent is not None and me.parent.type == "member_expression" and me.parent.child_by_field_name("object") == me:
            continue  # only outermost chains
        parts = _flatten_member(me)
        if not parts or len(parts) < 2:
            continue
        if parts[0] == "this":
            if len(parts) < 3 or parts[1] not in ctx.fields:
                continue
            base_type, path = ctx.fields[parts[1]], parts[2:]
        elif parts[0] in params:
            base_type, path = params[parts[0]], parts[1:]
        else:
            continue
        core, is_coll = unwrap_type(base_type)
        if is_coll or core in EXTERNAL_TS_TYPES:
            continue  # `items.length`, `event.target`: members of an array or a DOM type, not of the model
        if core[:1].isupper() and path:
            # Drop a trailing method call (`.subscribe`, `.map`) — only property reads matter here.
            if me.parent is not None and me.parent.type == "call_expression":
                path = path[:-1]
            if path:
                add("tsread", f"{core}.{'.'.join(path)}", {"type": core, "path": path})


def _flatten_member(node: TSNode) -> list[str]:
    parts: list[str] = []
    cur = node
    while cur is not None and cur.type in ("member_expression", "non_null_expression"):
        if cur.type == "non_null_expression":
            cur = cur.named_children[0] if cur.named_children else None
            continue
        parts.append(text(cur.child_by_field_name("property")))
        cur = cur.child_by_field_name("object")
    if cur is None:
        return []
    if cur.type == "this":
        parts.append("this")
    elif cur.type == "identifier":
        parts.append(text(cur))
    else:
        return []
    return list(reversed(parts))


def _add_http_call(call: TSNode, verb_name: str, mid: str, http_prefix: str, mname: str, method_ret: str,
                   http_seen: dict, ctx: _ClassCtx, facts: FileFacts) -> None:
    verb = HTTP_VERBS[verb_name.lower()]
    args = call.child_by_field_name("arguments")
    url_node = args.named_children[0] if args is not None and args.named_children else None
    parts = _url_parts(url_node, ctx, 0) if url_node is not None else None
    url = normalize_url_parts(parts) if parts is not None else None
    base, absolute = url_base(parts or [])
    targs = call.child_by_field_name("type_arguments")
    resp_text = text(targs).strip("<>") if targs is not None else ""
    if not resp_text and method_ret:
        resp_text = method_ret
    resp, resp_coll = unwrap_type(resp_text)
    # Stable id: verb + URL, numbered only among identical calls in the same method, so inserting a call
    # does not shift (and mark as modified) every later call.
    key = (verb, url or "?")
    http_seen[key] = http_seen.get(key, 0) + 1
    hid = f"{http_prefix}@{verb} {url or '?'}" + (f"#{http_seen[key]}" if http_seen[key] > 1 else "")
    facts.nodes.append(Node(hid, "http_call", f"{verb} {url or '?'}", WEBAPP, facts.path, line(call), end_line(call),
                            sig_hash(verb, url, resp, resp_coll),
                            {"verb": verb, "url": url or "", "raw_url": text(url_node)[:200], "response_type": resp,
                             "response_collection": resp_coll,
                             "method": f"{ctx.name}.{mname}" if ctx.name else mname,
                             "url_base": base, "url_absolute": absolute}))
    facts.edges.append(Edge(mid, hid, CALLS))
    if url:
        facts.refs.append(Ref(hid, "http", f"{verb} {url}", {"verb": verb, "url": url, "base": base,
                                                             "absolute": absolute}))
    if resp[:1].isupper():
        facts.refs.append(Ref(hid, "ts_type", resp, {"edge": "returns"}))


# ── URL pattern evaluation ───────────────────────────────────────────────────



def _url_parts(node: TSNode, ctx: Optional[_ClassCtx], depth: int) -> Optional[list[tuple[str, str]]]:
    if depth > 4 or node is None:
        return None
    t = node.type
    if t == "string":
        return [("lit", _string_of(node))]
    if t == "template_string":
        out: list[tuple[str, str]] = []
        for c in node.named_children:
            if c.type == "string_fragment":
                out.append(("lit", text(c)))
            elif c.type == "template_substitution":
                inner = c.named_children[0] if c.named_children else None
                sub = _url_parts(inner, ctx, depth + 1) if inner is not None and _is_this_field(inner, ctx) else None
                out.extend(sub if sub else [("var", text(inner))])
        return out
    if t == "binary_expression":
        # Flatten the whole `a + "b?x=" + c + "&y=" + d` chain iteratively: long left-nested chains are common and
        # must not hit the depth limit (which only bounds recursive inlining of `this.x` initialisers).
        operands: list[TSNode] = []
        stack = [node]
        while stack:
            cur = stack.pop()
            while cur.type == "parenthesized_expression" and len(cur.named_children) == 1:
                cur = cur.named_children[0]
            if cur.type == "binary_expression" and len(operands) < 200:
                left, right = cur.child_by_field_name("left"), cur.child_by_field_name("right")
                stack.extend(x for x in (right, left) if x is not None)
            else:
                operands.append(cur)
        out = []
        for op in operands:
            sub = _url_parts(op, ctx, depth + 1)
            out.extend(sub or [("var", text(op))])
            if any(kind == "lit" and "?" in val for kind, val in (sub or [])):
                break  # the query string: nothing after the first '?' is part of the path
        return out
    if t == "parenthesized_expression" and node.named_children:
        return _url_parts(node.named_children[0], ctx, depth + 1)
    if _is_this_field(node, ctx):
        return _url_parts(ctx.inits[text(node)[5:]], ctx, depth + 1)
    if t in ("member_expression", "identifier"):
        return [("var", text(node))]
    return None


def _is_this_field(node: TSNode, ctx: Optional[_ClassCtx]) -> bool:
    return (ctx is not None and node.type == "member_expression" and text(node).startswith("this.")
            and text(node)[5:] in ctx.inits)


def url_base(parts: list[tuple[str, str]]) -> tuple[Optional[str], bool]:
    """The base-URL expression in front of the path: ([var(env.apiUrl)], lit('/x')) → ('env.apiUrl', False).
    Returns (None, absolute) when the URL starts with a literal (absolute when it has a scheme and host);
    ('', False) when several expressions form the base."""
    lead: list[str] = []
    for kind, val in parts:
        if kind == "lit":
            if not val:
                continue
            if lead:
                break
            return None, bool(re.match(r"^[a-z]+://", val, re.I))
        lead.append(val)
    if len(lead) == 1:
        return lead[0].strip(), False
    return ("" if lead else None), False


def normalize_url_parts(parts: list[tuple[str, str]]) -> Optional[str]:
    """[var(env.apiUrl), lit('/orders/'), var(id)] → '/orders/{}'. Leading vars are treated as the base URL."""
    s = ""
    started = False
    for kind, val in parts:
        if kind == "lit":
            val = re.sub(r"^[a-z]+://[^/]+", "", val, flags=re.I)
            if val:
                started = True
            s += val
        elif started:
            s += "\x00"
    s = s.split("?")[0].split("#")[0]
    segs = []
    for seg in s.split("/"):
        if not seg:
            continue
        if seg.startswith(":"):
            segs.append("{}")
        elif "\x00" in seg:
            # `"Dash/KpiData" + type`: a literal prefix glued to a runtime value is a partial segment `kpidata*`,
            # not a whole-segment placeholder (it only matches an endpoint segment starting with that prefix).
            prefix = seg.split("\x00", 1)[0]
            segs.append(prefix.lower() + "*" if prefix else "{}")
        else:
            segs.append(seg.lower())
    if not segs:
        return None
    return "/" + "/".join(segs)


# ── templates ────────────────────────────────────────────────────────────────

_INTERP = re.compile(r"\{\{(.*?)\}\}", re.S)
_BINDING = re.compile(r"""(?:\[\(?[\w.\-@]+\)?\]|\([\w.:\-]+\)|\*\w+|\bbind-[\w-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_BLOCK = re.compile(r"@(?:if|for|switch|case|else\s+if|defer)\s*\(")
_NGFOR = re.compile(r"\blet\s+(\w+)\s+of\s+([^;\"']+)")
_FOR_BLOCK = re.compile(r"^\s*(\w+)\s+of\s+([^;]+)")
_AS = re.compile(r"(.+?)\s*;?\s*\bas\s+(\w+)\s*$", re.S)
_CHAIN = re.compile(r"(?<![\w$.'\"])([a-zA-Z_$][\w$]*)(?:\(\))?((?:\s*[?!]?\.\s*[a-zA-Z_$][\w$]*(?:\(\))?)+)")
_LET = re.compile(r"@let\s+([a-zA-Z_$][\w$]*)\s*=\s*([^;]+);")
_CUSTOM_TAG = re.compile(r"<([a-z][\w]*-[\w-]*)\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>", re.S)
_PROP_BINDING = re.compile(r"\[\(?([\w\-]+)\)?\]\s*=")
_TEMPLATE_GLOBALS = {"$event", "$any", "Math", "JSON", "window", "document", "console", "Number", "String", "Date"}


def index_template_file(path: str, source: str) -> FileFacts:
    facts = FileFacts(repo=WEBAPP, path=path)
    tid = template_id(path)
    facts.nodes.append(Node(tid, "ng_template", posixpath.basename(path), WEBAPP, path, 1,
                            source.count("\n") + 1, sig_hash(re.sub(r"\s+", " ", source)), {}))
    _template_refs(tid, source, facts, 1)
    return facts


def _block_expressions(source: str) -> list[tuple[str, int]]:
    out = []
    for m in _BLOCK.finditer(source):
        depth, i = 1, m.end()
        while i < len(source) and depth:
            depth += {"(": 1, ")": -1}.get(source[i], 0)
            i += 1
        out.append((source[m.end(): i - 1], m.start()))
    return out


def template_expressions(source: str) -> tuple[list[tuple[str, int]], dict[str, dict]]:
    """All bound expressions with their offsets, plus template-local aliases."""
    exprs: list[tuple[str, int]] = []
    aliases: dict[str, dict] = {}
    for m in _INTERP.finditer(source):
        exprs.append((m.group(1), m.start()))
    for m in _BINDING.finditer(source):
        exprs.append((m.group(1) if m.group(1) is not None else m.group(2), m.start()))
    for m in _LET.finditer(source):
        exprs.append((m.group(2), m.start()))
        aliases[m.group(1)] = {"expr": m.group(2).strip(), "iter": False}
    for expr, pos in _block_expressions(source):
        exprs.append((expr, pos))
        fm = _FOR_BLOCK.match(expr)
        if fm:
            aliases[fm.group(1)] = {"expr": fm.group(2).strip(), "iter": True}
    for expr, _ in list(exprs):
        for fm in _NGFOR.finditer(expr):
            aliases[fm.group(1)] = {"expr": fm.group(2).strip(), "iter": True}
        am = _AS.match(expr.strip())
        if am and not _FOR_BLOCK.match(expr):
            aliases[am.group(2)] = {"expr": am.group(1).strip(), "iter": False}
    return exprs, aliases


def _template_refs(tid: str, source: str, facts: FileFacts, base_line: int) -> None:
    exprs, aliases = template_expressions(source)
    # Aliases are resolved at link time against the component's fields.
    for node in facts.nodes:
        if node.id == tid:
            node.attrs["aliases"] = aliases
    # Bindings to child-component inputs: `<app-order-card [order]="o">` → input `order` of that component.
    for m in _CUSTOM_TAG.finditer(source):
        tag = m.group(1)
        for b in _PROP_BINDING.finditer(m.group(2)):
            facts.refs.append(Ref(tid, "input", f"{tag}.{b.group(1)}",
                                  {"selector": tag, "input": b.group(1),
                                   "line": base_line + source.count("\n", 0, m.start())}))
    seen = set()
    for expr, pos in exprs:
        expr = re.sub(r"(['\"]).*?\1", "''", expr)  # drop string literals
        for m in _CHAIN.finditer(expr):
            base = m.group(1)
            if base in _TEMPLATE_GLOBALS or base in ("let", "of", "as", "track"):
                continue
            path = [p.replace("()", "") for p in re.split(r"\s*[?!]?\.\s*", m.group(2).strip()) if p]
            path = [p for p in path if p]
            key = ".".join([base] + path)
            if key in seen:
                continue
            seen.add(key)
            facts.refs.append(Ref(tid, "template", key,
                                  {"base": base, "path": path, "line": base_line + source.count("\n", 0, pos)}))
