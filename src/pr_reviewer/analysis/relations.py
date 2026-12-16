"""Full relations of a symbol: everything that depends on it and everything it depends on, as a graph.

Used by the Explore page. An edge `A -> B` always means "A uses B" (A calls, reads, references or maps to B), so
following edges backwards from a symbol gives what breaks when it changes, and following them forwards gives what
it needs. Structural `contains` edges (class → member, table → column) are not followed, except to bring in the
members of a class or table that was searched for.
"""
from __future__ import annotations

from collections import deque
from typing import Iterable

from ..graph.model import CONTAINS, KnowledgeGraph
from .layers import layers_used, node_layer

DIRECTIONS = ("both", "up", "down")
# Searching for one of these also brings in its members (columns of a table, methods of a class).
_OWNERS = {"db_table", "cs_type", "ts_class", "ts_model", "db_type"}
_MEMBER_KINDS = {"cs_method", "cs_property", "cs_field", "ts_method", "ts_prop", "db_column", "db_type_column"}
MAX_NODES = 250
MAX_FANOUT = 25      # neighbours followed per node and direction, so one hub (a logger, a base DTO) cannot flood the graph
MAX_MEMBERS = 40


def _label(g: KnowledgeGraph, node_id: str) -> str:
    n = g.nodes[node_id]
    if n.kind in _MEMBER_KINDS and not n.name.count("."):
        owner = g.parent(node_id)
        if owner is not None:
            return f"{owner.name}.{n.name}"
    return n.name


def relations_graph(g: KnowledgeGraph, start_ids: Iterable[str], depth: int = 3, direction: str = "both",
                    limit: int = MAX_NODES) -> dict:
    """Nodes and edges around `start_ids`, up to `depth` steps in the requested direction(s)."""
    direction = direction if direction in DIRECTIONS else "both"
    depth = max(1, min(int(depth), 8))
    info: dict[str, dict] = {}
    edges: dict[tuple[str, str, str], float] = {}
    truncated = False

    def add(node_id: str, d: int, side: str) -> bool:
        nonlocal truncated
        if node_id in info:
            return False
        if len(info) >= limit:
            truncated = True
            return False
        info[node_id] = {"depth": d, "side": side}
        return True

    seeds = [i for i in dict.fromkeys(start_ids) if i in g.nodes]
    for sid in seeds:
        add(sid, 0, "start")
    for sid in seeds:
        if g.nodes[sid].kind in _OWNERS:
            kids = [e for e in g.out_edges(sid, CONTAINS) if e.dst in g.nodes]
            if len(kids) > MAX_MEMBERS:
                truncated = True
            for e in kids[:MAX_MEMBERS]:
                if add(e.dst, 0, "start"):
                    edges[(e.src, e.dst, CONTAINS)] = 1.0
    roots = list(info)

    def walk(side: str) -> None:
        nonlocal truncated
        queue = deque((r, 0) for r in roots)
        seen = set(roots)
        while queue:
            cur, d = queue.popleft()
            if d >= depth:
                continue
            found = g.in_edges(cur) if side == "up" else g.out_edges(cur)
            found = [e for e in found if e.kind != CONTAINS and e.src in g.nodes and e.dst in g.nodes]
            if len(found) > MAX_FANOUT:
                truncated = True
                found = found[:MAX_FANOUT]
            for e in found:
                other = e.src if side == "up" else e.dst
                if other not in seen:
                    seen.add(other)
                    if add(other, d + 1, side):
                        queue.append((other, d + 1))
                if other in info:
                    edges[(e.src, e.dst, e.kind)] = e.confidence

    if direction in ("both", "up"):
        walk("up")
    if direction in ("both", "down"):
        walk("down")

    # Relations among the nodes already shown (e.g. two dependents that also call each other).
    for nid in list(info):
        for e in g.out_edges(nid):
            if e.kind != CONTAINS and e.dst in info:
                edges.setdefault((e.src, e.dst, e.kind), e.confidence)

    nodes = []
    for nid, meta in info.items():
        n = g.nodes[nid]
        nodes.append({"id": nid, "label": _label(g, nid), "kind": n.kind, "repo": n.repo, "file": n.file,
                      "line": n.line, "depth": meta["depth"], "side": meta["side"], "layer": node_layer(n)})
    return {"nodes": nodes,
            "edges": [{"source": s, "target": t, "kind": k, "confidence": round(c, 2), "inferred": c < 1.0}
                      for (s, t, k), c in edges.items()],
            "layers": layers_used(x["layer"] for x in nodes),
            "truncated": truncated, "direction": direction, "depth": depth}
