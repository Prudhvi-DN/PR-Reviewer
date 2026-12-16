"""Blast radius: everything that (transitively) depends on what the PR changed."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ..graph.model import CONTAINS, KnowledgeGraph, Node
from .diff import NodeChange

# Kinds that are members of a container; dependents of the container are touched too.
_MEMBERS = {"cs_property", "cs_method", "ts_prop", "ts_method", "db_column", "db_type_column", "http_call"}
# Nodes worth reporting as impact (skip the structural noise).
REPORTABLE = {"cs_type", "cs_method", "cs_property", "api_endpoint", "ts_class", "ts_model", "ts_method", "ts_prop",
              "http_call", "ng_template", "db_table", "db_column", "db_proc", "db_view", "db_function",
              "db_trigger", "db_type", "db_type_column", "cs_enum", "ts_enum"}


@dataclass
class Impacted:
    node: Node
    depth: int
    confidence: float
    seed: str
    path: list[str] = field(default_factory=list)   # node ids from seed to this node

    @property
    def repo(self) -> str:
        return self.node.repo


@dataclass
class Impact:
    items: dict[str, Impacted]
    seeds: list[str]

    def outside(self, changed_paths: dict[str, set[str]]) -> list[Impacted]:
        """Impacted nodes in files the PR did not touch."""
        return [i for i in self.items.values()
                if i.node.file and i.node.file not in changed_paths.get(i.node.repo, set())]

    def by_repo(self) -> dict[str, list[Impacted]]:
        out: dict[str, list[Impacted]] = {}
        for i in self.items.values():
            out.setdefault(i.node.repo, []).append(i)
        return out


def _walk(g: KnowledgeGraph, seed: str, max_depth: int, items: dict[str, Impacted], max_nodes: int) -> None:
    queue = deque([(seed, 0, 1.0, [seed])])
    best: dict[str, float] = {seed: 1.0}
    while queue and len(items) < max_nodes:
        nid, depth, conf, path = queue.popleft()
        if depth >= max_depth:
            continue
        nexts: list[tuple[str, float]] = [(e.src, conf * e.confidence) for e in g.in_edges(nid) if e.kind != CONTAINS]
        node = g.nodes.get(nid)
        if node is not None and node.kind in _MEMBERS:
            parent = g.parent(nid)
            if parent is not None:
                nexts += [(e.src, conf * 0.5) for e in g.in_edges(parent.id) if e.kind != CONTAINS]
        for nxt, c in nexts:
            if c < 0.15 or best.get(nxt, 0) >= c or nxt not in g.nodes:
                continue
            best[nxt] = c
            n = g.nodes[nxt]
            if n.kind in REPORTABLE:
                cur = items.get(nxt)
                if cur is None or cur.confidence < c:
                    items[nxt] = Impacted(n, depth + 1, round(c, 2), seed, path + [nxt])
            queue.append((nxt, depth + 1, c, path + [nxt]))


def compute_impact(g0: KnowledgeGraph, g1: KnowledgeGraph, changes: dict[str, NodeChange],
                   max_depth: int = 6, max_nodes: int = 2000) -> Impact:
    items: dict[str, Impacted] = {}
    seeds: list[str] = []
    for ch in changes.values():
        if ch.node.kind not in REPORTABLE and ch.node.kind not in ("ng_template",):
            continue
        if ch.change == "added" and not ch.renamed_from:
            # A brand-new member only affects whoever depends on its container (enum value, NOT NULL column…).
            g, start = g1, (g1.parent(ch.id).id if g1.parent(ch.id) else None)
            if start is None or ch.node.kind not in ("db_column",):
                continue
        elif ch.change == "removed":
            g, start = g0, ch.id
        else:
            g, start = g1, ch.id
        seeds.append(start)
        _walk(g, start, max_depth, items, max_nodes)
    for s in seeds:
        items.pop(s, None)
    return Impact(items, seeds)

