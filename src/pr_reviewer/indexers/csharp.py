"""C# / ASP.NET Core indexer (tree-sitter).

Extracts types, properties, methods, API endpoints (attribute routing and
minimal APIs), call/member references, EF Core mappings and SQL embedded in
string literals. Name resolution across files happens later in the linkers.

Node / ref contract beyond the obvious fields (all keys below are always present
unless marked "only when"):

cs_type / cs_enum
    id        cs:type:<ns>.<Outer>.<Name>  (outer type chain included for nested types)
    name      short name;  attrs: outer (immediate outer type short name, "" if top-level),
    ns        namespace,   full (ns + outer chain + name, dotted)
cs_type only
    usings    namespaces imported by `using` directives in the file (no alias/static usings)
    routes    literal [Route] templates declared on the type itself
    route_inherited   only when: a controller with no [Route] of its own that inherits one
cs_property
    json_ignore       bool ([JsonIgnore], STJ or Newtonsoft; conditional ignores are False)
    json_ignore_condition  only when: `[JsonIgnore(Condition = X)]` with X not `Always`
    json_name_unknown only when: [JsonPropertyName]/[JsonProperty] name is not a literal;
                      json_name_expr holds the expression text, json_name stays "" (camelCase guess)
    Positional record parameters are emitted as cs_property exactly like declared properties.
api_endpoint (controllers)
    controller_class  declaring controller class name
    route_unknown     only when: the route template (or controller prefix) is not a literal;
                      route_expr holds the expression; id = "api:<VERB> <known prefix>#<Action>"
    needs_base_route  only when: no [Route] on the controller and its base class (declared in
                      another file) may supply one. Then route_inherited=True,
                      controller=<class name without "Controller">, relative_route=<raw action
                      template>, and id = "api:<VERB> /[base:<controller lower>]/<template>"
                      (provisional; the linker should complete it from the base's `routes`).
api_endpoint (minimal APIs)
    minimal_api=True; group_prefix (only when: MapGroup prefixes applied);
    registered_in (only when: registered inside a method) = cs:method id
Ref kind "sql_proc" (and "sql" refs whose text starts with EXEC) data:
    line; params (only when known): sorted parameter names without "@";
    result_type (only when known): last generic arg of Query*/ExecuteScalar*/SqlQuery* calls.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import NamedTuple, Optional

from tree_sitter import Node as TSNode

from ..config import WEBAPI
from ..graph.model import ACCEPTS, CONTAINS, HANDLED_BY, RETURNS, Edge, FileFacts, Node, Ref
from .base import body_hash, end_line, is_test_path, line, sig_hash, text, ts_parser, unwrap_type, walk

TYPE_DECLS = {"class_declaration", "interface_declaration", "record_declaration", "struct_declaration", "enum_declaration"}
HTTP_ATTRS = {"httpget": "GET", "httppost": "POST", "httpput": "PUT", "httpdelete": "DELETE", "httppatch": "PATCH"}
MINIMAL_API = {"MapGet": "GET", "MapPost": "POST", "MapPut": "PUT", "MapDelete": "DELETE", "MapPatch": "PATCH"}
SQL_START = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH|EXEC|EXECUTE)\b", re.IGNORECASE)
EXEC_START = re.compile(r"^\s*(EXEC|EXECUTE)\b", re.IGNORECASE)
PROC_NAME = re.compile(r"^\[?\w+\]?(\.\[?\w+\]?)?$")
RESULT_METHODS = re.compile(r"^(Query|ExecuteScalar|SqlQuery)")
STRING_TYPES = {"string_literal", "verbatim_string_literal", "raw_string_literal"}
SCALARS = {
    "int", "long", "short", "byte", "sbyte", "uint", "ulong", "ushort", "string", "bool", "decimal",
    "double", "float", "char", "guid", "datetime", "datetimeoffset", "timespan", "dateonly", "timeonly",
    "byte[]", "int32", "int64", "int16", "boolean", "single",
}


def type_id(ns: str, name: str) -> str:
    return f"cs:type:{ns + '.' if ns else ''}{name}"


def normalize_route(route: str) -> str:
    r = route.strip().lstrip("~").strip("/").lower()
    r = re.sub(r"\{[^}]*\}", "{}", r)
    r = re.sub(r"/+", "/", r)
    return "/" + r if r else "/"


def endpoint_id(verb: str, route: str) -> str:
    return f"api:{verb} {normalize_route(route)}"


class _Attr(NamedTuple):
    name: str                          # as written, without namespace
    args: list                         # positional args: literal string value, or None when not a literal
    named: dict                        # Name = value: literal string value, or None when not a literal
    raw_args: list                     # positional args as source text
    raw_named: dict                    # named args as source text
    target: str = ""                   # `[property: X]` → "property"

    @property
    def short(self) -> str:
        return self.name.removesuffix("Attribute")


def _literal(node: Optional[TSNode]) -> Optional[str]:
    """String value of a literal (or `nameof(X.Y)` → "Y"); None for anything else."""
    if node is None:
        return None
    if node.type in STRING_TYPES:
        return _string_value(node)
    if node.type == "invocation_expression" and text(node.child_by_field_name("function")) == "nameof":
        return re.split(r"[.\s]", text(node.child_by_field_name("arguments")).strip("()").strip())[-1] or None
    return None


def _attributes(decl: TSNode) -> list[_Attr]:
    """Attributes on a declaration (or parameter)."""
    out = []
    for al in decl.named_children:
        if al.type != "attribute_list":
            continue
        target = ""
        for attr in al.named_children:
            if attr.type == "attribute_target_specifier":
                target = text(attr).rstrip(":").strip()
                continue
            if attr.type != "attribute":
                continue
            name = text(attr.child_by_field_name("name")).split(".")[-1]
            args, named, raw_args, raw_named = [], {}, [], {}
            arglist = next((c for c in attr.named_children if c.type == "attribute_argument_list"), None)
            for arg in (arglist.named_children if arglist is not None else []):
                if arg.type != "attribute_argument":
                    continue
                name_node = arg.child_by_field_name("name")
                value = next((c for c in reversed(arg.named_children) if c != name_node and c.type != "name_colon"), None)
                if name_node is not None:
                    named[text(name_node)] = _literal(value)
                    raw_named[text(name_node)] = text(value)
                else:
                    args.append(_literal(value))
                    raw_args.append(text(value))
            out.append(_Attr(name, args, named, raw_args, raw_named, target))
    return out


def _qualified_core(type_text: str, core: str) -> str:
    """Keep the qualifier the code wrote: `Models.Tables.Program p` → 'Models.Tables.Program' (code qualifies a name
    exactly when the short name would bind to another type, e.g. an entry-point `Program`). Otherwise `core`."""
    m = re.search(r"((?:\w+\.)+)" + re.escape(core) + r"\b", re.sub(r"\s+|global::", "", type_text or ""))
    return m.group(1) + core if m else core


def _string_value(node: TSNode) -> str:
    t = text(node)
    if t.startswith('@"') or t.startswith('$"') or t.startswith('$@"') or t.startswith('@$"'):
        t = t[t.index('"'):]
    if t.startswith('"""'):
        return t.strip('"')
    return t[1:-1] if t.startswith('"') and t.endswith('"') else t


def _decl_type(decl: TSNode) -> str:
    t = decl.child_by_field_name("type") or decl.child_by_field_name("returns")
    return text(t)


def _decl_line(decl: TSNode) -> int:
    """Line of the declaration's identifier (not of the first attribute above it)."""
    name = decl.child_by_field_name("name")
    return line(name if name is not None else decl)


def _base_names(decl: TSNode) -> list[str]:
    for c in decl.named_children:
        if c.type == "base_list":
            return [text(b) for b in c.named_children if b.type not in ("argument_list",)]
    return []


def _short_base(base: str) -> str:
    return re.sub(r"<.*$", "", base.strip()).split(".")[-1]


def _is_interface_name(name: str) -> bool:
    return len(name) > 1 and name[0] == "I" and name[1].isupper()


def _route_bases(bases: list[str]) -> list[str]:
    """Base classes that might carry a [Route] (not ControllerBase/Controller, not interfaces)."""
    return [_short_base(b) for b in bases
            if _short_base(b) not in ("ControllerBase", "Controller") and not _is_interface_name(_short_base(b))]


def _arg_values(arguments: Optional[TSNode]) -> list[TSNode]:
    """Expression of each direct argument of an argument_list."""
    out = []
    for a in (arguments.named_children if arguments is not None else []):
        if a.type == "argument" and a.named_children:
            out.append(a.named_children[-1])
    return out


class _TypeCtx:
    def __init__(self, ns: str, name: str, node_id: str, members: dict[str, str]):
        self.ns = ns
        self.name = name
        self.id = node_id
        self.members = members  # field/property name → declared type text


class _FileCtx:
    def __init__(self, usings: list[str], classes: dict[str, tuple[list[str], list[str]]]):
        self.usings = usings
        self.classes = classes  # class name → (literal [Route] templates, base names), same file only


def _usings(root: TSNode) -> list[str]:
    out: list[str] = []
    for ud in walk(root, {"using_directive"}, stop=TYPE_DECLS):
        t = re.sub(r"^\s*(global\s+)?using\s+", "", text(ud)).rstrip(";").strip()
        if "=" in t or t.startswith("static ") or not t:
            continue
        if t not in out:
            out.append(t)
    return out


def _own_routes(attrs: list[_Attr]) -> list[Optional[str]]:
    return [a.args[0] for a in attrs if a.short == "Route" and a.args]


def index_csharp(path: str, source: str) -> FileFacts:
    facts = FileFacts(repo=WEBAPI, path=path)
    tree = ts_parser("csharp").parse(source.encode("utf-8"))
    test_file = is_test_path(path)
    ef: dict = {"dbsets": [], "tables": [], "columns": [], "entities": []}
    classes = {}
    for c in walk(tree.root_node, {"class_declaration"}):
        cname = text(c.child_by_field_name("name"))
        if cname and cname not in classes:
            classes[cname] = ([r for r in _own_routes(_attributes(c)) if r is not None], _base_names(c))
    fctx = _FileCtx(_usings(tree.root_node), classes)
    top_level: list[TSNode] = []

    def visit(node: TSNode, ns: str) -> None:
        for child in node.named_children:
            if child.type == "file_scoped_namespace_declaration":
                ns = text(child.child_by_field_name("name"))
            elif child.type == "namespace_declaration":
                inner = text(child.child_by_field_name("name"))
                body = child.child_by_field_name("body")
                if body is not None:
                    visit(body, f"{ns}.{inner}" if ns else inner)
            elif child.type in TYPE_DECLS:
                _index_type(child, ns, facts, ef, test_file, fctx)
            elif child.type == "global_statement":
                top_level.append(child)

    visit(tree.root_node, "")
    if top_level:
        _index_minimal_apis(top_level, facts, None)
    if any(ef.values()):
        facts.extra["ef"] = ef
    return facts


def _join_route(prefix: str, route: str) -> str:
    if not prefix:
        return route
    return prefix.rstrip("/") + "/" + route.lstrip("/")


def _index_minimal_apis(roots: list[TSNode], facts: FileFacts, owner_mid: Optional[str]) -> None:
    """app.MapGet("/orders/{id}", ...) anywhere, with `var g = app.MapGroup("/api")` prefixes."""
    groups: dict[str, str] = {}

    def prefix_of(expr: Optional[TSNode]) -> str:
        if expr is None:
            return ""
        if expr.type == "identifier":
            return groups.get(text(expr), "")
        if expr.type == "invocation_expression":
            fn = expr.child_by_field_name("function")
            if fn is not None and fn.type == "member_access_expression":
                base = prefix_of(fn.child_by_field_name("expression"))
                if text(fn.child_by_field_name("name")).split("<")[0] == "MapGroup":
                    vals = _arg_values(expr.child_by_field_name("arguments"))
                    lit = _literal(vals[0]) if vals else None
                    return _join_route(base, lit) if lit is not None else base
                return base  # .WithTags(...), .RequireAuthorization() keep the builder's prefix
        if expr.type == "parenthesized_expression" and expr.named_children:
            return prefix_of(expr.named_children[0])
        return ""

    for root in roots:
        for n in walk(root):
            if n.type == "variable_declarator":
                name_node = n.child_by_field_name("name") or (n.named_children[0] if n.named_children else None)
                value = n.named_children[-1] if len(n.named_children) > 1 else None
                if value is not None and "MapGroup" in text(value):
                    groups[text(name_node)] = prefix_of(value)
                continue
            if n.type == "assignment_expression":
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                if left is not None and left.type == "identifier" and right is not None and "MapGroup" in text(right):
                    groups[text(left)] = prefix_of(right)
                continue
            if n.type != "invocation_expression":
                continue
            fn = n.child_by_field_name("function")
            if fn is None or fn.type != "member_access_expression":
                continue
            verb = MINIMAL_API.get(text(fn.child_by_field_name("name")))
            args = n.child_by_field_name("arguments")
            if not verb or args is None or not args.named_children:
                continue
            first = args.named_children[0]
            lit = next(iter(walk(first, STRING_TYPES)), None) if first.type == "argument" else None
            if lit is None:
                continue
            prefix = prefix_of(fn.child_by_field_name("expression"))
            route = _join_route(prefix, _string_value(lit))
            eid = endpoint_id(verb, route)
            attrs = {"verb": verb, "route": route, "minimal_api": True}
            if prefix:
                attrs["group_prefix"] = prefix
            if owner_mid:
                attrs["registered_in"] = owner_mid
            facts.nodes.append(Node(eid, "api_endpoint", f"{verb} {normalize_route(route)}", WEBAPI, facts.path,
                                    line(n), end_line(n), sig_hash(text(args)), attrs))


def _resolve_base_routes(base: str, fctx: _FileCtx, depth: int = 0) -> Optional[list[str]]:
    """[Route] templates inherited from `base` when it is declared in this file.
    None: base not in this file (unknown); []: base chain in this file carries no [Route]."""
    if depth > 5 or base not in fctx.classes:
        return None
    routes, bases = fctx.classes[base]
    if routes:
        return routes
    nxt = _route_bases(bases)
    return _resolve_base_routes(nxt[0], fctx, depth + 1) if nxt else []


def _index_type(decl: TSNode, ns: str, facts: FileFacts, ef: dict, test_file: bool, fctx: _FileCtx,
                outer_chain: str = "") -> None:
    name = text(decl.child_by_field_name("name"))
    if not name:
        return
    local = f"{outer_chain}.{name}" if outer_chain else name
    tid = type_id(ns, local)
    full = f"{ns}.{local}" if ns else local
    outer = outer_chain.split(".")[-1] if outer_chain else ""
    kind = decl.type.replace("_declaration", "")
    attrs = _attributes(decl)
    bases = _base_names(decl)
    attr_names = {a.name.lower().removesuffix("attribute") for a in attrs}

    if decl.type == "enum_declaration":
        values = [text(m.child_by_field_name("name")) for m in walk(decl, {"enum_member_declaration"})]
        facts.nodes.append(Node(tid, "cs_enum", name, WEBAPI, facts.path, _decl_line(decl), end_line(decl),
                                sig_hash(values), {"namespace": ns, "values": values, "is_test": test_file,
                                                   "outer": outer, "ns": ns, "full": full}))
        return

    is_controller = name.endswith("Controller") or "apicontroller" in attr_names or any(
        b.split("<")[0] in ("ControllerBase", "Controller") for b in bases)
    is_dbcontext = any(b.split("<")[0].endswith("DbContext") for b in bases)

    # Controller route prefixes: own [Route], else inherited from a base class.
    own_routes = _own_routes(attrs)
    route_inherited = needs_base = False
    prefixes: list[Optional[str]] = list(own_routes) or [""]
    if is_controller and not own_routes:
        rbases = _route_bases(bases)
        if rbases:
            resolved = _resolve_base_routes(rbases[0], fctx)
            if resolved is None:
                route_inherited = needs_base = True
            elif resolved:
                route_inherited = True
                prefixes = list(resolved)

    tattrs = {"namespace": ns, "type_kind": kind, "bases": bases, "is_controller": is_controller,
              "is_dbcontext": is_dbcontext, "is_test": test_file, "attributes": sorted(attr_names), "outer": outer,
              "ns": ns, "full": full, "usings": list(fctx.usings), "routes": [r for r in own_routes if r is not None]}
    if route_inherited:
        tattrs["route_inherited"] = True
    facts.nodes.append(Node(
        tid, "cs_type", name, WEBAPI, facts.path, _decl_line(decl), end_line(decl),
        sig_hash(kind, bases, sorted(attr_names)), tattrs,
    ))
    for b in bases:
        facts.refs.append(Ref(tid, "type", unwrap_type(b)[0], {"edge": "implements", "base": b}))

    # [Table("Orders", Schema = "sales")]
    for a in attrs:
        if a.short == "Table" and a.args and a.args[0] is not None:
            ef["tables"].append({"entity": name, "table": a.args[0], "schema": a.named.get("Schema") or ""})
            ef["entities"].append(name)
    # IEntityTypeConfiguration<Order> classes configure Order.
    config_entity = None
    for b in bases:
        m = re.match(r"IEntityTypeConfiguration<(\w+)>", b)
        if m:
            config_entity = m.group(1)
            ef["entities"].append(config_entity)

    body = decl.child_by_field_name("body")
    members: dict[str, str] = {}
    # Primary constructor parameters act like fields.
    plist = next((c for c in decl.named_children if c.type == "parameter_list"), None)
    ctor_params = [p for p in (plist.named_children if plist is not None else []) if p.type == "parameter"]
    for p in ctor_params:
        members[text(p.child_by_field_name("name"))] = text(p.child_by_field_name("type"))
    for m in (body.named_children if body is not None else []):
        if m.type == "field_declaration":
            vd = next((c for c in m.named_children if c.type == "variable_declaration"), None)
            if vd is not None:
                ftype = text(vd.child_by_field_name("type"))
                for d in vd.named_children:
                    if d.type == "variable_declarator":
                        members[text(d.child_by_field_name("name") or d.named_children[0])] = ftype
        elif m.type == "property_declaration":
            members[text(m.child_by_field_name("name"))] = text(m.child_by_field_name("type"))

    ctx = _TypeCtx(ns, name, tid, members)

    # Positional records: `record OrderDto(int Id, string Status)` declares public properties.
    # (Class / struct primary-constructor parameters are not properties.)
    if decl.type == "record_declaration":
        declared = {text(m.child_by_field_name("name")) for m in (body.named_children if body is not None else [])
                    if m.type == "property_declaration"}
        for p in ctor_params:
            pname = text(p.child_by_field_name("name"))
            if pname and pname not in declared:
                _emit_property(pname, text(p.child_by_field_name("type")), _attributes(p),
                               _decl_line(p), end_line(p), ctx, facts, ef, is_dbcontext)

    if body is None:
        return

    for m in body.named_children:
        if m.type == "property_declaration":
            _index_property(m, ctx, facts, ef, is_dbcontext)
        elif m.type in ("method_declaration", "constructor_declaration"):
            mid = _index_method(m, ctx, facts, is_ctor=m.type == "constructor_declaration")
            if is_controller and m.type == "method_declaration":
                _index_endpoint(m, ctx, mid, prefixes, needs_base, route_inherited, facts)
            _scan_ef_fluent(m, config_entity, ef)
        elif m.type in TYPE_DECLS:
            _index_type(m, ns, facts, ef, test_file, fctx, outer_chain=local)
        elif m.type == "field_declaration":
            _index_fields(m, ctx, facts)


def _index_fields(decl: TSNode, ctx: _TypeCtx, facts: FileFacts) -> None:
    """Fields and constants become nodes so `Type.Field` and `this._field` resolve (and renames are seen)."""
    mods = {text(c) for c in decl.named_children if c.type == "modifier"}
    vd = next((c for c in decl.named_children if c.type == "variable_declaration"), None)
    if vd is None:
        return
    ftype = text(vd.child_by_field_name("type"))
    core, is_coll = unwrap_type(ftype)
    for d in vd.named_children:
        if d.type != "variable_declarator":
            continue
        fname = text(d.child_by_field_name("name") or d.named_children[0])
        fid = f"{ctx.id.replace('cs:type:', 'cs:field:')}.{fname}"
        if any(n.id == fid for n in facts.nodes):
            continue
        facts.nodes.append(Node(
            fid, "cs_field", fname, WEBAPI, facts.path, line(d), end_line(d),
            sig_hash(ftype, sorted(mods & {"const", "static", "readonly"})),
            {"type": ftype, "core_type": core, "is_collection": is_coll, "owner": ctx.name,
             "const": "const" in mods, "static": "static" in mods}))
        facts.edges.append(Edge(ctx.id, fid, CONTAINS))


def _index_property(decl: TSNode, ctx: _TypeCtx, facts: FileFacts, ef: dict, is_dbcontext: bool) -> None:
    _emit_property(text(decl.child_by_field_name("name")), text(decl.child_by_field_name("type")),
                   _attributes(decl), _decl_line(decl), end_line(decl), ctx, facts, ef, is_dbcontext)


def _emit_property(pname: str, ptype: str, attrs: list[_Attr], start: int, end: int, ctx: _TypeCtx,
                   facts: FileFacts, ef: dict, is_dbcontext: bool) -> None:
    attrs = [a for a in attrs if a.target in ("", "property")]
    attr_map = {a.short: a for a in attrs}
    json_name, json_expr = "", None
    for key in ("JsonPropertyName", "JsonProperty"):
        a = attr_map.get(key)
        if a is None or json_name or json_expr is not None:
            continue
        if a.args:
            if a.args[0] is not None:
                json_name = a.args[0]
            else:
                json_expr = a.raw_args[0]
        elif "PropertyName" in a.named:
            if a.named["PropertyName"] is not None:
                json_name = a.named["PropertyName"]
            else:
                json_expr = a.raw_named["PropertyName"]
    ignore = attr_map.get("JsonIgnore")
    condition = ignore.raw_named.get("Condition") if ignore is not None else None
    json_ignore = ignore is not None and (condition is None or condition.split(".")[-1] == "Always")
    col = attr_map.get("Column")
    column = col.args[0] if col is not None and col.args and col.args[0] is not None else ""
    pid = f"{ctx.id.replace('cs:type:', 'cs:prop:')}.{pname}"
    core, is_coll = unwrap_type(ptype)
    # Extra sig parts only when present, so signatures of unaffected properties stay stable.
    extra_sig = []
    if json_ignore:
        extra_sig.append("json_ignore")
    elif condition is not None:
        extra_sig.append(f"json_ignore_condition={condition}")
    if json_expr is not None:
        extra_sig.append(f"json_name_expr={json_expr}")
    pattrs = {"type": ptype, "core_type": core, "is_collection": is_coll, "nullable": ptype.endswith("?"),
              "json_name": json_name, "column": column, "not_mapped": "NotMapped" in attr_map,
              "is_key": "Key" in attr_map, "owner": ctx.name, "json_ignore": json_ignore}
    if condition is not None and not json_ignore:
        pattrs["json_ignore_condition"] = condition
    if json_expr is not None:
        pattrs["json_name_unknown"] = True
        pattrs["json_name_expr"] = json_expr
    facts.nodes.append(Node(
        pid, "cs_property", pname, WEBAPI, facts.path, start, end,
        sig_hash(ptype, json_name, column, "NotMapped" in attr_map, *extra_sig), pattrs,
    ))
    facts.edges.append(Edge(ctx.id, pid, CONTAINS))
    if core and core[0].isupper():
        facts.refs.append(Ref(pid, "type", core, {"edge": "uses"}))
    if is_dbcontext:
        m = re.match(r"^DbSet<(\w+)>$", ptype.replace(" ", ""))
        if m:
            ef["dbsets"].append({"context": ctx.name, "prop": pname, "entity": m.group(1)})


def _params(decl: TSNode) -> list[dict]:
    plist = decl.child_by_field_name("parameters")
    out = []
    if plist is None:
        return out
    for p in plist.named_children:
        if p.type != "parameter":
            continue
        pattrs = {a.short for a in _attributes(p)}
        out.append({"name": text(p.child_by_field_name("name")), "type": text(p.child_by_field_name("type")),
                    "from": sorted(a for a in pattrs if a.startswith("From")),
                    "required": bool(pattrs & {"Required", "BindRequired"}),
                    "default": any(c.type == "=" for c in p.children)})
    return out


def _index_method(decl: TSNode, ctx: _TypeCtx, facts: FileFacts, is_ctor: bool) -> str:
    mname = ".ctor" if is_ctor else text(decl.child_by_field_name("name"))
    mid = f"{ctx.id.replace('cs:type:', 'cs:method:')}.{mname}"
    params = _params(decl)
    ret = "" if is_ctor else _decl_type(decl)
    body = decl.child_by_field_name("body")
    if body is None:  # expression-bodied: `=> expr`
        body = next((c for c in decl.named_children if c.type == "arrow_expression_clause"), None)
    node = Node(
        mid, "cs_method", mname, WEBAPI, facts.path, _decl_line(decl), end_line(decl),
        sig_hash(ret, [p["type"] for p in params]),
        {"owner": ctx.name, "return_type": ret, "params": params, "body": body_hash(body),
         "abstract": body is None},
    )
    # Overloads share a node; fold their signatures.
    existing = next((n for n in facts.nodes if n.id == mid), None)
    if existing:
        existing.sig = sig_hash(existing.sig, node.sig)
        existing.attrs["body"] = sig_hash(existing.attrs["body"], node.attrs["body"])
        existing.end_line = max(existing.end_line, node.end_line)
    else:
        facts.nodes.append(node)
        facts.edges.append(Edge(ctx.id, mid, CONTAINS))

    for t in [ret] + [p["type"] for p in params]:
        core = unwrap_type(t)[0]
        if core and core[0].isupper():
            facts.refs.append(Ref(mid, "type", core, {"edge": "uses"}))
    if body is not None:
        _scan_body(body, mid, ctx, params, facts)
        if "Map" in text(body):
            _index_minimal_apis([body], facts, mid)
    return mid


def _anon_names(anon: TSNode) -> list[str]:
    """Member names of `new { A = x, b, o.C }` → ["A", "b", "C"]."""
    names, seg = [], []
    for c in list(anon.children) + [None]:
        if c is None or c.type == ",":
            if seg:
                if any(s.type == "=" for s in seg):
                    first = next((s for s in seg if s.is_named), None)
                    if first is not None:
                        names.append(text(first))
                else:
                    expr = next((s for s in reversed(seg) if s.is_named), None)
                    if expr is not None:
                        if expr.type == "member_access_expression":
                            names.append(text(expr.child_by_field_name("name")))
                        elif expr.type == "identifier":
                            names.append(text(expr))
            seg = []
        elif c.type not in ("new", "{", "}"):
            seg.append(c)
    return names


def _sql_param_name(creation: TSNode) -> Optional[str]:
    """`new SqlParameter("@x", ...)` / `new SqlParameter { ParameterName = "@x" }` → "x"."""
    vals = _arg_values(creation.child_by_field_name("arguments"))
    lit = _literal(vals[0]) if vals else None
    if lit is None:
        for assign in walk(creation, {"assignment_expression"}):
            if text(assign.child_by_field_name("left")) == "ParameterName":
                lit = _literal(assign.child_by_field_name("right"))
                break
    return lit.lstrip("@") if lit else None


def _is_param_creation(n: TSNode) -> bool:
    return n.type == "object_creation_expression" and bool(
        re.search(r"\w*Parameter$", text(n.child_by_field_name("type"))))


def _param_index(body: TSNode, scope: dict[str, str]) -> dict[str, list[str]]:
    """Variable → parameter names added to it in this method (ADO.NET commands, Dapper DynamicParameters)."""
    by_var: dict[str, list[str]] = defaultdict(list)
    param_vars: dict[str, str] = {}
    for d in walk(body, {"variable_declarator"}):
        vname = text(d.child_by_field_name("name") or d.named_children[0])
        value = d.named_children[-1] if len(d.named_children) > 1 else None
        if value is None or value.type != "object_creation_expression":
            continue
        if _is_param_creation(value):
            pn = _sql_param_name(value)
            if pn:
                param_vars[vname] = pn
        elif text(value.child_by_field_name("type")).endswith("DynamicParameters"):
            for anon in walk(value, {"anonymous_object_creation_expression"}):
                by_var[vname].extend(_anon_names(anon))
    for inv in walk(body, {"invocation_expression"}):
        fn = inv.child_by_field_name("function")
        if fn is None or fn.type != "member_access_expression":
            continue
        mname = text(fn.child_by_field_name("name")).split("<")[0]
        recv = fn.child_by_field_name("expression")
        arguments = inv.child_by_field_name("arguments")
        vals = _arg_values(arguments)
        if recv is not None and recv.type == "member_access_expression" and text(recv.child_by_field_name("name")) == "Parameters":
            owner = text(recv.child_by_field_name("expression"))
            if mname not in ("Add", "AddWithValue", "AddRange"):
                continue
            first = _literal(vals[0]) if vals else None
            if first is not None and mname != "AddRange":
                by_var[owner].append(first.lstrip("@"))
            for creation in walk(arguments, {"object_creation_expression"}):
                if _is_param_creation(creation):
                    pn = _sql_param_name(creation)
                    if pn:
                        by_var[owner].append(pn)
            for v in vals:
                if v.type == "identifier" and text(v) in param_vars:
                    by_var[owner].append(param_vars[text(v)])
        elif recv is not None and recv.type == "identifier" and "DynamicParameters" in scope.get(text(recv), ""):
            if mname == "Add":
                first = _literal(vals[0]) if vals else None
                if first is not None:
                    by_var[text(recv)].append(first.lstrip("@"))
            elif mname == "AddDynamicParams":
                for anon in walk(arguments, {"anonymous_object_creation_expression"}):
                    by_var[text(recv)].extend(_anon_names(anon))
    return by_var


def _declared_var(node: TSNode) -> Optional[str]:
    """`var cmd = new SqlCommand(...)` → "cmd" for the creation expression."""
    p = node.parent
    if p is not None and p.type == "equals_value_clause":
        p = p.parent
    if p is not None and p.type == "variable_declarator":
        return text(p.child_by_field_name("name") or p.named_children[0])
    return None


def _proc_call_data(lit: TSNode, index: dict[str, list[str]]) -> dict:
    """params / result_type for the call that executes the command text `lit`."""
    data: dict = {}
    names: Optional[list[str]] = None
    parent = lit.parent
    call = None
    if parent is not None and parent.type == "argument" and parent.parent is not None:
        call = parent.parent.parent
    if parent is not None and parent.type == "assignment_expression":  # cmd.CommandText = "..."
        left = parent.child_by_field_name("left")
        if left is not None and left.type == "member_access_expression":
            names = index.get(text(left.child_by_field_name("expression")))
        else:  # new SqlCommand { CommandText = "..." }
            creation = parent
            while creation is not None and creation.type != "object_creation_expression":
                creation = creation.parent
            var = _declared_var(creation) if creation is not None else None
            names = index.get(var) if var else None
    elif call is not None and call.type in ("invocation_expression", "object_creation_expression"):
        vals = _arg_values(call.child_by_field_name("arguments"))
        anon = next((v for v in vals if v.type == "anonymous_object_creation_expression"), None)
        if anon is None:  # new DynamicParameters(new { ... }) inline
            anon = next((a for v in vals if v.type == "object_creation_expression"
                         for a in walk(v, {"anonymous_object_creation_expression"})), None)
        if anon is not None:
            names = _anon_names(anon)
        else:
            for v in vals:
                if v.type == "identifier" and text(v) in index:
                    names = index[text(v)]
                    break
            if names is None and call.type == "object_creation_expression":
                var = _declared_var(call)
                names = index.get(var) if var else None
        if call.type == "invocation_expression":
            fn = call.child_by_field_name("function")
            gname = fn.child_by_field_name("name") if fn is not None and fn.type == "member_access_expression" else fn
            if gname is not None and gname.type == "generic_name":
                ident = next((c for c in gname.named_children if c.type == "identifier"), None)
                targs = next((c for c in gname.named_children if c.type == "type_argument_list"), None)
                if ident is not None and targs is not None and RESULT_METHODS.match(text(ident)) and targs.named_children:
                    data["result_type"] = text(targs.named_children[-1])
    if names is not None:
        data["params"] = sorted(set(names))
    return data


def _scan_body(body: TSNode, mid: str, ctx: _TypeCtx, params: list[dict], facts: FileFacts) -> None:
    scope: dict[str, str] = dict(ctx.members)
    scope.update({p["name"]: p["type"] for p in params})
    # Typed locals: `OrderDto x = ...`, `var x = new Order()`.
    for vd in walk(body, {"variable_declaration"}):
        vtype = vd.child_by_field_name("type")
        for d in vd.named_children:
            if d.type != "variable_declarator":
                continue
            vname = text(d.child_by_field_name("name") or d.named_children[0])
            if vtype is not None and vtype.type != "implicit_type":
                scope[vname] = text(vtype)
            else:
                new = next(iter(walk(d, {"object_creation_expression"})), None)
                if new is not None:
                    scope[vname] = text(new.child_by_field_name("type"))

    # Local functions and lambda-typed locals are called by bare name but are not members of the class.
    local_fns = {text(f.child_by_field_name("name")) for f in walk(body, {"local_function_statement"})}
    lambdas = {text(d.child_by_field_name("name") or d.named_children[0])
               for d in walk(body, {"variable_declarator"}) if any(c.type == "lambda_expression" for c in walk(d, {"lambda_expression"}))}

    seen: set[tuple] = set()

    def add(kind: str, target: str, data: Optional[dict] = None) -> None:
        if (kind, target) not in seen:
            seen.add((kind, target))
            facts.refs.append(Ref(mid, kind, target, data or {}))

    body_text = text(body)
    uses_proc = "StoredProcedure" in body_text
    pindex: Optional[dict[str, list[str]]] = None

    def proc_data(lit: TSNode) -> dict:
        nonlocal pindex
        if pindex is None:
            pindex = _param_index(body, scope)
        return _proc_call_data(lit, pindex)

    for n in walk(body):
        if n.type == "member_access_expression":
            recv = n.child_by_field_name("expression")
            member = text(n.child_by_field_name("name")).split("<")[0]
            if recv is None or not member:
                continue
            if recv.type == "this_expression" or text(recv) == "this":
                add("member", f"{ctx.name}.{member}")
            elif recv.type == "identifier":
                rname = text(recv)
                if rname in scope:
                    core, is_coll = unwrap_type(scope[rname])
                    if not is_coll:  # `list.Add` / `.Count` / `.Where` belong to the collection, not its item type
                        add("member", f"{_qualified_core(scope[rname], core)}.{member}")
                elif rname[:1].isupper():
                    add("member", f"{rname}.{member}")  # static access / enum value
        elif n.type == "invocation_expression":
            fn = n.child_by_field_name("function")
            if fn is not None and fn.type in ("identifier", "generic_name"):
                fname = text(fn).split("<")[0]
                if fname not in local_fns and fname not in lambdas and fname not in scope:
                    add("member", f"{ctx.name}.{fname}")
        elif n.type == "object_creation_expression":
            core = unwrap_type(text(n.child_by_field_name("type")))[0]
            if core:
                add("type", core, {"edge": "uses"})
                core = _qualified_core(text(n.child_by_field_name("type")), core)
                # new OrderDto { Status = ... } assigns members of OrderDto.
                init = n.child_by_field_name("initializer") or next(
                    (c for c in n.named_children if c.type == "initializer_expression"), None)
                for assign in (init.named_children if init is not None else []):
                    left = assign.child_by_field_name("left") if assign.type == "assignment_expression" else None
                    if left is not None and left.type == "identifier":
                        add("member", f"{core}.{text(left)}")
        elif n.type in ("string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression"):
            val = _string_value(n)
            if SQL_START.match(val):
                data = {"line": line(n)}
                if EXEC_START.match(val) and ("sql", val[:4000]) not in seen:
                    data.update(proc_data(n))
                add("sql", val[:4000], data)
            elif uses_proc and PROC_NAME.match(val) and not val.isdigit() and _is_command_text(n):
                target = val.replace("[", "").replace("]", "")
                if ("sql_proc", target) not in seen:
                    add("sql_proc", target, {"line": line(n), **proc_data(n)})


def _is_command_text(lit: TSNode) -> bool:
    """A string used as a command: first argument of a call / `new SqlCommand(...)`, or `CommandText = "..."`."""
    parent = lit.parent
    if parent is not None and parent.type == "argument":
        args = parent.parent
        return args is not None and args.named_children and args.named_children[0] == parent
    if parent is not None and parent.type == "assignment_expression":
        return text(parent.child_by_field_name("left")).endswith("CommandText")
    return False


def _index_endpoint(decl: TSNode, ctx: _TypeCtx, mid: str, prefixes: list[Optional[str]], needs_base: bool,
                    route_inherited: bool, facts: FileFacts) -> None:
    attrs = _attributes(decl)
    # (verb, template or None when not a literal, raw template text)
    verbs: list[tuple[str, Optional[str], str]] = []
    method_routes = [(a.args[0], a.raw_args[0]) for a in attrs if a.short == "Route" and a.args]
    for a in attrs:
        verb = HTTP_ATTRS.get(a.name.lower().removesuffix("attribute"))
        if not verb:
            continue
        if a.args:  # only the first positional argument (or Template = "...") is a route; Name/Order are not
            verbs.append((verb, a.args[0], a.raw_args[0]))
        elif "Template" in a.named:
            verbs.append((verb, a.named["Template"], a.raw_named["Template"]))
        else:
            verbs.append((verb, "", ""))
    if not verbs:
        return
    mname = text(decl.child_by_field_name("name"))
    controller = ctx.name.removesuffix("Controller")
    params = _params(decl)
    ret_core, ret_coll = unwrap_type(_decl_type(decl))
    if ret_core.lower() in ("iactionresult", "actionresult", "iresult", "void", "task"):
        ret_core = ""
    body_param = next((p for p in params if "FromBody" in p["from"]), None)
    sig = sig_hash([(p["name"], p["type"]) for p in params], ret_core, ret_coll)

    def tokens(r: str) -> str:
        # Route tokens are case-insensitive in ASP.NET Core: [controller], [Controller], [ACTION]…
        r = re.sub(r"\[controller\]", lambda _: controller, r, flags=re.IGNORECASE)
        return re.sub(r"\[action\]", lambda _: mname, r, flags=re.IGNORECASE)

    for verb, template, raw in verbs:
        templates = [(template, raw)] if template != "" else (method_routes or [("", "")])
        for tmpl, tmpl_raw in templates:
            for prefix in prefixes:
                extra: dict = {}
                absolute = tmpl is not None and tmpl.startswith(("/", "~/"))
                if tmpl is None or (prefix is None and not absolute and not needs_base):
                    # Non-literal template (or controller prefix): don't invent a route.
                    known = "" if needs_base or prefix is None else tokens(prefix)
                    route = known
                    eid = f"api:{verb} " + normalize_route(f"[base:{controller}]" if needs_base else known) + f"#{mname}"
                    extra.update(route_unknown=True, route_expr=tmpl_raw if tmpl is None else "[Route] on controller")
                    if needs_base:
                        extra.update(needs_base_route=True, route_inherited=True, controller=controller)
                elif needs_base and not absolute:  # prefix lives on a base class in another file
                    route = tokens(tmpl)
                    eid = f"api:{verb} " + normalize_route(f"[base:{controller}]/{route}")
                    extra.update(needs_base_route=True, route_inherited=True, relative_route=tmpl,
                                 controller=controller)
                else:
                    route = tmpl if absolute else f"{prefix}/{tmpl}" if prefix else tmpl
                    route = tokens(route)
                    eid = endpoint_id(verb, route)
                    if route_inherited:
                        extra["route_inherited"] = True
                nattrs = {"verb": verb, "route": route, "controller": ctx.name, "action": mname,
                          "params": params, "return_type": ret_core, "return_collection": ret_coll,
                          "body_type": unwrap_type(body_param["type"])[0] if body_param else "",
                          "controller_class": ctx.name,
                          "attributes": sorted({a.name.lower().removesuffix("attribute") for a in attrs})}
                nattrs.update(extra)
                facts.nodes.append(Node(
                    eid, "api_endpoint", eid.split(":", 1)[1], WEBAPI, facts.path,
                    _decl_line(decl), end_line(decl), sig, nattrs,
                ))
                facts.edges.append(Edge(eid, mid, HANDLED_BY))
                if ret_core:
                    facts.refs.append(Ref(eid, "type", ret_core, {"edge": RETURNS}))
                if body_param:
                    facts.refs.append(Ref(eid, "type", unwrap_type(body_param["type"])[0], {"edge": ACCEPTS}))


def _chain_root(expr: Optional[TSNode]) -> str:
    """Leftmost identifier of `entity.Property(...).HasColumnName` style chains."""
    while expr is not None:
        if expr.type == "identifier":
            return text(expr)
        if expr.type == "member_access_expression":
            expr = expr.child_by_field_name("expression")
        elif expr.type == "invocation_expression":
            expr = expr.child_by_field_name("function")
        else:
            return ""
    return ""


def _lambda_entity(inv: TSNode, root: str) -> tuple[bool, Optional[str]]:
    """(root is a lambda parameter, entity) for `modelBuilder.Entity<Order>(entity => entity.ToTable(...))`."""
    p = inv.parent
    while p is not None:
        if p.type == "lambda_expression":
            pnames = re.findall(r"\w+", text(p.child_by_field_name("parameters")))
            if root in pnames:
                arg = p.parent
                owner = arg.parent.parent if arg is not None and arg.type == "argument" and arg.parent is not None else None
                if owner is not None and owner.type == "invocation_expression":
                    m = re.search(r"Entity<(\w+)>\s*$", text(owner.child_by_field_name("function")))
                    if m:
                        return True, m.group(1)
                return True, None
        p = p.parent
    return False, None


def _scan_ef_fluent(decl: TSNode, config_entity: Optional[str], ef: dict) -> None:
    """modelBuilder.Entity<Order>().ToTable("Orders", "sales") / .Property(e => e.X).HasColumnName("x"),
    the lambda form `modelBuilder.Entity<Order>(e => { e.ToTable(...); })` and
    `builder.ToTable(...)` inside IEntityTypeConfiguration<Order>.Configure."""
    for inv in walk(decl, {"invocation_expression"}):
        fn = inv.child_by_field_name("function")
        if fn is None or fn.type != "member_access_expression":
            continue
        method = text(fn.child_by_field_name("name"))
        if method not in ("ToTable", "HasColumnName"):
            continue
        chain_node = fn.child_by_field_name("expression")
        chain = text(chain_node)
        m = re.search(r"Entity<(\w+)>", chain)
        if m:
            entity = m.group(1)
        else:
            in_lambda, entity = _lambda_entity(inv, _chain_root(chain_node))
            if not in_lambda:
                entity = config_entity
        if not entity:
            continue
        strings = [_string_value(v) for v in _arg_values(inv.child_by_field_name("arguments")) if v.type in STRING_TYPES]
        if not strings:
            continue
        if method == "ToTable":
            ef["tables"].append({"entity": entity, "table": strings[0], "schema": strings[1] if len(strings) > 1 else ""})
        else:
            pm = re.search(r"Property(?:<[^>]*>)?\s*\(\s*(?:\w+\s*=>\s*\w+\.(\w+)|\"(\w+)\")\s*\)", chain)
            if pm:
                ef["columns"].append({"entity": entity, "prop": pm.group(1) or pm.group(2), "column": strings[0]})
        ef["entities"].append(entity)
