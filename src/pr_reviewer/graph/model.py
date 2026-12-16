"""Knowledge graph data model.

Edges point from the *dependent* to the *dependency* ("A uses B" → A → B), so the
blast radius of a change to B is everything reachable from B by walking edges
backwards. `contains` edges (parent → member) are structural only.

Indexers never resolve names across files; they emit `Ref`s ("method X calls
member GetAsync on type IOrderService") which the linkers turn into edges once
the whole graph is known. Refs that fail to resolve are kept, because a ref that
resolved on develop but not on the PR is exactly how breakage is detected.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from typing import Iterable, Iterator, Optional

# Edge kinds
CONTAINS = "contains"          # class → member, table → column (structural)
CALLS = "calls"                # method → method
USES = "uses"                  # method → property / type / db object
HANDLED_BY = "handled_by"      # endpoint → controller action
RETURNS = "returns"            # endpoint / http call → DTO type
ACCEPTS = "accepts"            # endpoint → request body type
FETCHES = "fetches"            # angular http call → api endpoint
MAPS_FIELD = "maps_field"      # TS model prop → C# DTO prop
MAPS_TYPE = "maps_type"        # TS model → C# DTO
READS = "reads"                # template / TS code → TS prop
RENDERS = "renders"            # component → template
DISPATCHES = "dispatches"      # interface member → implementing member
IMPLEMENTS = "implements"      # class → interface / base
MAPS_TO = "maps_to"            # EF entity → table, EF prop → column
REFERENCES = "references"      # SQL object → table / column / proc
FOREIGN_KEY = "foreign_key"    # column → referenced column


@dataclass
class Node:
    id: str
    kind: str
    name: str
    repo: str
    file: str = ""
    line: int = 0
    end_line: int = 0
    sig: str = ""                       # compared across baseline/PR to detect modification
    attrs: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @staticmethod
    def from_dict(d: dict) -> "Node":
        return Node(**d)

    @property
    def location(self) -> str:
        return f"{self.repo}:{self.file}:{self.line}" if self.file else f"{self.repo}:{self.name}"


@dataclass
class Edge:
    src: str
    dst: str
    kind: str
    confidence: float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Ref:
    """An unresolved reference emitted by an indexer, resolved by a linker."""
    src: str
    kind: str          # call | member | type | http | template | sql | ef_table | ef_column | ...
    target: str        # the name being referenced (meaning depends on kind)
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def key(self) -> tuple:
        return (self.src, self.kind, self.target)


@dataclass
class FileFacts:
    """Everything one indexer learned from one file."""
    repo: str
    path: str
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    refs: list[Ref] = field(default_factory=list)
    extra: dict = field(default_factory=dict)   # indexer-specific (e.g. SQL ops)

    def to_dict(self) -> dict:
        return {
            "repo": self.repo,
            "path": self.path,
            "nodes": [n.to_dict() for n in self.nodes],
            "edges": [e.to_dict() for e in self.edges],
            "refs": [r.to_dict() for r in self.refs],
            "extra": self.extra,
        }

    @staticmethod
    def from_dict(d: dict) -> "FileFacts":
        return FileFacts(
            repo=d["repo"],
            path=d["path"],
            nodes=[Node.from_dict(n) for n in d["nodes"]],
            edges=[Edge(**e) for e in d["edges"]],
            refs=[Ref(**r) for r in d["refs"]],
            extra=d.get("extra", {}),
        )


@dataclass
class Resolution:
    ref: Ref
    dst: Optional[str]          # None when unresolved
    confidence: float = 1.0


class KnowledgeGraph:
    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {}
        self._out: dict[str, list[Edge]] = defaultdict(list)
        self._in: dict[str, list[Edge]] = defaultdict(list)
        self._edge_keys: set[tuple] = set()
        # ref.key → Resolution; lets rules compare what resolved on develop vs the PR
        self.resolutions: dict[tuple, Resolution] = {}
        self.warnings: list[str] = []
        self._sig_parts: dict[str, set[str]] = {}  # node id → part sigs of nodes merged under that id

    # ── building ──
    def add_node(self, node: Node) -> None:
        existing = self.nodes.get(node.id)
        if existing is None:
            self.nodes[node.id] = node
            return
        # Same id from two places (partial classes, overloads, getter/setter pairs, dev DB + repo). Keep the first
        # location, merge attrs and fold signatures so a change to any part is still seen. Node objects come from
        # cached FileFacts shared by the develop and PR graphs (and by repeated builds), so they are never mutated:
        # the merged node is a fresh copy, and the folded sig is the sorted set of part sigs (order-independent).
        parts = self._sig_parts.get(node.id)
        if parts is None:
            parts = self._sig_parts[node.id] = {existing.sig} if existing.sig else set()
        if node.sig:
            parts.add(node.sig)
        attrs = dict(existing.attrs)
        for k, v in node.attrs.items():
            cur = attrs.get(k)
            if k not in attrs:
                attrs[k] = v
            elif isinstance(cur, list) and isinstance(v, list):
                extra = [x for x in v if x not in cur]
                if extra:
                    attrs[k] = cur + extra       # e.g. `bases` declared on another part of a partial class
        self.nodes[node.id] = replace(existing, attrs=attrs, sig="|".join(sorted(parts)))

    def add_edge(self, edge: Edge) -> None:
        if edge.src == edge.dst:
            return
        key = (edge.src, edge.dst, edge.kind)
        if key in self._edge_keys:
            return
        self._edge_keys.add(key)
        self._out[edge.src].append(edge)
        self._in[edge.dst].append(edge)

    def add_facts(self, facts: Iterable[FileFacts]) -> list[Ref]:
        refs: list[Ref] = []
        for f in facts:
            for n in f.nodes:
                self.add_node(n)
            for e in f.edges:
                self.add_edge(e)
            refs.extend(f.refs)
        return refs

    def record(self, ref: Ref, dst: Optional[str], confidence: float = 1.0, edge_kind: Optional[str] = None) -> None:
        """Store a ref resolution and, when resolved, add the edge."""
        prev = self.resolutions.get(ref.key)
        if prev is not None and prev.dst is not None and dst is None:
            return  # keep an earlier successful resolution
        self.resolutions[ref.key] = Resolution(ref, dst, confidence)
        if dst is not None and edge_kind:
            self.add_edge(Edge(ref.src, dst, edge_kind, confidence))

    # ── queries ──
    def out_edges(self, node_id: str, kind: Optional[str] = None) -> list[Edge]:
        return [e for e in self._out.get(node_id, ()) if kind is None or e.kind == kind]

    def in_edges(self, node_id: str, kind: Optional[str] = None) -> list[Edge]:
        return [e for e in self._in.get(node_id, ()) if kind is None or e.kind == kind]

    def edges(self) -> Iterator[Edge]:
        for lst in self._out.values():
            yield from lst

    def children(self, node_id: str) -> list[Node]:
        return [self.nodes[e.dst] for e in self.out_edges(node_id, CONTAINS) if e.dst in self.nodes]

    def parent(self, node_id: str) -> Optional[Node]:
        for e in self.in_edges(node_id, CONTAINS):
            return self.nodes.get(e.src)
        return None

    def by_kind(self, *kinds: str) -> list[Node]:
        return [n for n in self.nodes.values() if n.kind in kinds]

    def find(self, query: str, limit: int = 20) -> list[Node]:
        q = query.lower()
        exact = [n for n in self.nodes.values() if n.name.lower() == q or n.id.lower() == q]
        if exact:
            return exact[:limit]
        return [n for n in self.nodes.values() if q in n.id.lower() or q in n.file.lower()][:limit]

    def stats(self) -> dict:
        by_kind: dict[str, int] = defaultdict(int)
        for n in self.nodes.values():
            by_kind[n.kind] += 1
        by_edge: dict[str, int] = defaultdict(int)
        for e in self.edges():
            by_edge[e.kind] += 1
        unresolved: dict[str, int] = defaultdict(int)
        for r in self.resolutions.values():
            if r.dst is None:
                unresolved[r.ref.kind] += 1
        return {"nodes": dict(by_kind), "edges": dict(by_edge), "unresolved_refs": dict(unresolved)}
