"""Semantic diff between the baseline graph and the 'develop + PR' graph."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from ..graph.model import KnowledgeGraph, Node
from ..indexers.sql import canonical_type

# Node kinds that represent a member of a container (used for rename pairing).
MEMBER_KINDS = {"cs_property", "cs_field", "cs_method", "ts_prop", "ts_method", "db_column", "db_type_column"}


@dataclass
class NodeChange:
    id: str
    change: str                 # added | removed | modified
    node: Node                  # head node (base node for removals)
    base: Optional[Node] = None
    details: list[str] = field(default_factory=list)
    renamed_to: Optional[str] = None      # for removals paired with an addition
    renamed_from: Optional[str] = None

    @property
    def signature_changed(self) -> bool:
        return any(not d.startswith("body") for d in self.details)


def _details(a: Node, b: Node) -> list[str]:
    out = []
    k = b.kind
    if k in ("cs_property", "ts_prop"):
        if a.attrs.get("type") != b.attrs.get("type"):
            out.append(f"type: {a.attrs.get('type')} → {b.attrs.get('type')}")
        for key in ("json_name", "json_ignore", "json_name_unknown", "column", "not_mapped", "optional"):
            if a.attrs.get(key) != b.attrs.get(key):
                out.append(f"{key}: {a.attrs.get(key)!r} → {b.attrs.get(key)!r}")
    elif k in ("cs_method", "ts_method"):
        if a.sig != b.sig:
            out.append(f"signature: ({_params(a)}) → ({_params(b)})")
        if a.attrs.get("body") != b.attrs.get("body"):
            out.append("body changed")
    elif k == "api_endpoint":
        for key in ("params", "return_type", "return_collection", "body_type"):
            if a.attrs.get(key) != b.attrs.get(key):
                out.append(f"{key}: {_short(a.attrs.get(key))} → {_short(b.attrs.get(key))}")
    elif k in ("db_column", "db_type_column"):
        for key in ("type", "nullable", "default", "identity"):
            if key == "type" and canonical_type(a.attrs.get(key)) == canonical_type(b.attrs.get(key)):
                continue                  # DATETIME2 vs DATETIME2(7), DECIMAL vs DECIMAL(18,0): same type
            if a.attrs.get(key) != b.attrs.get(key):
                out.append(f"{key}: {a.attrs.get(key)} → {b.attrs.get(key)}")
    elif k == "db_proc":
        ap, bp = _proc_params(a), _proc_params(b)
        if ap is not None and bp is not None and ap != bp:
            out.append(f"parameters: ({', '.join(ap)}) → ({', '.join(bp)})")
        ao, bo = a.attrs.get("outputs"), b.attrs.get("outputs")
        if ao is not None and bo is not None and ao != bo:
            out.append(f"result columns: ({', '.join(ao)}) → ({', '.join(bo)})")
        if not out and a.sig != b.sig:
            out.append("body changed")
    elif k == "db_type":
        ac, bc = a.attrs.get("columns", {}), b.attrs.get("columns", {})
        if [c for c in bc if c not in ac]:
            out.append(f"columns added: {', '.join(c for c in bc if c not in ac)}")
        if [c for c in ac if c not in bc]:
            out.append(f"columns removed: {', '.join(c for c in ac if c not in bc)}")
        for c in ac:
            if c in bc and canonical_type(ac[c]) != canonical_type(bc[c]):
                out.append(f"column {c} type: {ac[c]} → {bc[c]}")
    elif k in ("cs_enum", "ts_enum"):
        av, bv = a.attrs.get("values", []), b.attrs.get("values", [])
        added, removed = [v for v in bv if v not in av], [v for v in av if v not in bv]
        if added:
            out.append(f"values added: {', '.join(added)}")
        if removed:
            out.append(f"values removed: {', '.join(removed)}")
    elif k == "http_call":
        for key in ("verb", "url", "response_type"):
            if a.attrs.get(key) != b.attrs.get(key):
                out.append(f"{key}: {a.attrs.get(key)} → {b.attrs.get(key)}")
    elif k == "db_table":
        au, bu = {tuple(u) for u in a.attrs.get("uniques", [])}, {tuple(u) for u in b.attrs.get("uniques", [])}
        for u in bu - au:
            out.append(f"unique added: ({', '.join(u)})")
        afk = {(tuple(f["columns"]), f["ref_table"]) for f in a.attrs.get("fks", [])}
        for cols, ref in {(tuple(f["columns"]), f["ref_table"]) for f in b.attrs.get("fks", [])} - afk:
            out.append(f"foreign key added: ({', '.join(cols)}) → {ref}")
    if not out and a.sig != b.sig and k not in ("db_column", "db_type_column"):
        out.append("body changed" if k.startswith(("db_", "ng_")) else "definition changed")
    return out


def _proc_params(n: Node) -> Optional[list[str]]:
    p = n.attrs.get("params")
    if p is None:
        return None
    return [f"@{x['name']} {x.get('type', '')}" + (" = …" if x.get("default") is not None else "") for x in p]


def _params(n: Node) -> str:
    p = n.attrs.get("params", [])
    if isinstance(p, dict):
        return ", ".join(f"{k}: {v}" for k, v in p.items())
    return ", ".join(f"{x.get('type')} {x.get('name')}" for x in p)


def _short(v) -> str:
    if isinstance(v, list):
        return "[" + ", ".join(f"{x.get('type')} {x.get('name')}" if isinstance(x, dict) else str(x) for x in v) + "]"
    return str(v)


def graph_diff(g0: KnowledgeGraph, g1: KnowledgeGraph) -> dict[str, NodeChange]:
    changes: dict[str, NodeChange] = {}
    for nid, b in g1.nodes.items():
        a = g0.nodes.get(nid)
        if a is None:
            changes[nid] = NodeChange(nid, "added", b)
        elif a.sig != b.sig or a.attrs.get("body") != b.attrs.get("body"):
            d = _details(a, b)
            if d:
                changes[nid] = NodeChange(nid, "modified", b, a, d)
    for nid, a in g0.nodes.items():
        if nid not in g1.nodes:
            changes[nid] = NodeChange(nid, "removed", a, a)
    _pair_renames(g0, g1, changes)
    return changes


def _core(n: Node):
    """What must be identical for a removed and an added member to be the same member under a new name."""
    a = n.attrs
    if n.kind in ("cs_method", "ts_method"):
        params = a.get("params", [])
        if isinstance(params, dict):
            ptypes = tuple(params.values())
        else:
            ptypes = tuple(str(x.get("type")) if isinstance(x, dict) else str(x) for x in params)
        return ("method", ptypes, a.get("return_type"))
    if n.kind in ("db_column", "db_type_column"):
        # type + nullability + default + identity: an unrelated NOT NULL column of the same type is not a rename
        return ("column", n.sig)
    return ("member", a.get("type"))


def _ordinal(g: KnowledgeGraph, parent_id: Optional[str], n: Node) -> int:
    if parent_id is None:
        return -1
    sibs = sorted((c for c in g.children(parent_id) if c.kind == n.kind), key=lambda c: (c.line, c.id))
    return next((i for i, c in enumerate(sibs) if c.id == n.id), -1)


def _pair_renames(g0: KnowledgeGraph, g1: KnowledgeGraph, changes: dict[str, NodeChange]) -> None:
    """Pair a removed member with an added one as a rename only when it is unambiguous: same parent, same kind,
    same type (methods: same parameter types and return type), the added member takes the removed member's place
    (same line, or same position among its siblings), and it is the only candidate on both sides. An explicit
    rename (sp_rename → renamed_from) must still be in the same table."""
    removed = [c for c in changes.values() if c.change == "removed" and c.node.kind in MEMBER_KINDS]
    added = [c for c in changes.values() if c.change == "added" and c.node.kind in MEMBER_KINDS]
    parent0 = {r.id: g0.parent(r.id) for r in removed}
    parent1 = {a.id: g1.parent(a.id) for a in added}

    def same_parent(r: NodeChange, a: NodeChange) -> bool:
        rp, ap = parent0[r.id], parent1[a.id]
        return rp is not None and ap is not None and rp.id == ap.id

    def pair(r: NodeChange, a: NodeChange) -> None:
        r.renamed_to, a.renamed_from = a.id, r.id

    used: set[str] = set()
    for r in removed:                     # explicit renames first
        old_name = r.id.rsplit(".", 1)[-1]
        for a in added:
            if a.id not in used and a.node.kind == r.node.kind and same_parent(r, a) \
                    and (a.node.attrs.get("renamed_from") or "").lower() == old_name:
                pair(r, a)
                used.add(a.id)
                break

    groups: dict[tuple, tuple[list, list]] = {}
    for r in removed:
        if r.renamed_to is None and parent0[r.id] is not None:
            groups.setdefault((parent0[r.id].id, r.node.kind, _core(r.node)), ([], []))[0].append(r)
    for a in added:
        if a.id not in used and parent1[a.id] is not None:
            key = (parent1[a.id].id, a.node.kind, _core(a.node))
            if key in groups:
                groups[key][1].append(a)
    for (pid, _, _), (rs, adds) in groups.items():
        if len(rs) != 1 or len(adds) != 1:
            continue                      # ambiguous: more than one candidate on a side
        r, a = rs[0], adds[0]
        # A line number or position only means "the same place" within one file: line 3 of Tables/A.sql and a
        # column added at line 3 of a release script are unrelated.
        if r.node.file != a.node.file:
            continue
        same_line = bool(r.node.line) and a.node.line == r.node.line
        if same_line or _ordinal(g0, pid, r.node) == _ordinal(g1, pid, a.node) >= 0:
            pair(r, a)
            used.add(a.id)
