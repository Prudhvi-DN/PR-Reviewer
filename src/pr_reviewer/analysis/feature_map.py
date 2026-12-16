"""A feature map for non-technical readers: what a feature touches, as a few named boxes in three lanes.

Where `relations.py` shows every method and column, this groups them into the things a person would name: a screen, an
API, a stored procedure, a table. Each box belongs to one lane (what users see, services behind it, where data lives),
carries a plain name and a plain kind, and links to other boxes. Data shapes (DTOs, models, interfaces) are not shown;
the boxes they connect are linked straight to each other instead.
"""
from __future__ import annotations

import re
import weakref
from collections import defaultdict
from typing import Iterable, Optional

from ..graph.model import CONTAINS, KnowledgeGraph, Node
from ..indexers.base import is_test_path
from .layers import layers_used, unit_layer

LANES = [
    {"id": "screens", "title": "What users see"},
    {"id": "services", "title": "Services behind it"},
    {"id": "data", "title": "Where data lives"},
]
_LANE_OF_REPO = {"webapp": "screens", "webapi": "services", "database": "data"}

# Nodes that become a box. Endpoints, calls and templates have no parent, so they join the box found in their file.
_BOX_KINDS = {"ts_class", "cs_type", "db_table", "db_proc", "db_view", "db_function", "db_trigger",
              "ts_model", "ts_enum", "cs_enum", "db_type"}
_FILE_MEMBERS = {"api_endpoint", "http_call", "ng_template"}
_SEARCHABLE = _BOX_KINDS | {"api_endpoint"}

# Shown as a box: others are left out and their neighbours linked directly.
_SHAPE_KINDS = {"ts_model", "ts_enum", "cs_enum", "db_type"}
_SHAPE_NAME = re.compile(r"(Dto|DTO|Model|ViewModel|Request|Response|Entity|Entities|Result|Options|Settings|Config|"
                         r"Args|Command|Query|Item|Row|Param|Params|Details|Info|Payload|Filter|Filters|Input|Output|Weight)$")
_NOISE_NAME = re.compile(r"(Module|RoutingModule|Directive|Pipe|Guard|Interceptor|Resolver|Pipe)$")
_RELEVANT_UNRESOLVED = {"http", "sql_table", "sql_column", "sql_proc", "ef_table", "ef_column", "template", "api_field"}

MAX_BOXES = 11          # boxes shown besides the searched ones (product view)
MAX_BOXES_DEV = 150     # developer view draws the whole chain: procedures, views, triggers and internal classes too
HUB_DEPENDENTS = 12     # a service or table that more than this many screens/services depend on is shared, not a feature part
HUB_FAN_IN = 25         # a code box used by more than this many others is shared plumbing, not part of a feature
MAX_FANOUT = 10         # neighbours followed per box and side
MAX_PARTS = 12
MAX_BRIDGE_HOPS = 6        # hidden boxes looked through between two shown ones (table ← procedure ← repository ← service ← API)
MAX_BRIDGE_FRONTIER = 300
MAX_SAMPLES = 3            # code links kept as evidence for each link between two boxes

_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[_\-]+")


def humanize(name: str) -> str:
    """`App.CpPlanRollupDays` → `Cp plan rollup days`; `ScenarioController` → `Scenario`."""
    name = name.split(".")[-1] if re.match(r"^[A-Za-z]+\.[A-Za-z]", name) and "/" not in name else name
    for pre in ("usp_", "sp_", "fn_", "vw_", "tbl_", "tbl", "Usp", "Sp_"):
        if name.startswith(pre) and len(name) > len(pre) + 2 and (name[len(pre)].isupper() or pre.endswith("_")):
            name = name[len(pre):]
            break
    for suf in ("Component", "Controller", "Service", "Repository", "Manager", "Handler"):
        if name.endswith(suf) and len(name) > len(suf) + 1:
            name = name[: -len(suf)]
            break
    words = [w for w in _SPLIT.split(name) if w]
    if not words:
        return name
    out = " ".join(w if (w.isupper() and len(w) > 1) else w.lower() for w in words)   # keep acronyms (AHT, DWH)
    return out[0].upper() + out[1:]


_DB_KINDS = {"db_table": "Table", "db_proc": "Stored procedure", "db_view": "View", "db_function": "Function",
             "db_trigger": "Trigger"}


def is_displayed(n: Node, dev: bool = False) -> bool:
    """Product view: only what a product reader recognises is drawn: screens, services (APIs) and data (tables).
    Stored procedures, views, triggers, internal services and data-access classes sit between those, so they are looked
    through. Developer view draws them all."""
    if dev:   # plain helper classes (models, settings) are still looked through: they are not something a developer opens a map for
        return kind_label(n) not in ("Item", "App code", "Service code")
    return kind_label(n) in _SHOWN or (n.kind == "db_table")


_SHOWN = {"Screen", "API", "Table"}


def display_kind(n: Node, dev: bool = False) -> str:
    k = kind_label(n)
    if dev:
        return k
    if k == "API":
        return "Service"
    if k.endswith("table") or k == "Table":
        return "Data" if k == "Table" else k.split()[0] + " data"
    return k


def kind_label(n: Node) -> str:
    if n.kind in _DB_KINDS:
        schema = n.name.split(".")[0] if "." in n.name else ""
        base = _DB_KINDS[n.kind]
        # App is the main schema; another one (Audit, Staging) is worth saying, since the same name can exist in both
        return f"{schema} {base.lower()}" if schema and schema.lower() not in ("app", "dbo") else base
    if n.kind == "ts_class":
        if n.name.endswith("Component") or n.name.endswith("Page"):
            return "Screen"
        if n.name.endswith("Service"):
            return "App service"
        return "App code"
    if n.kind == "cs_type":
        if n.name.endswith("Controller"):
            return "API"
        if n.name.endswith("Service"):
            return "Service"
        if n.name.endswith("Repository"):
            return "Data access"
        return "Service code"
    return "Item"


class _Index:
    """Per graph, built once: which box each node belongs to, the members of each box, and the links between boxes."""

    def __init__(self, g: KnowledgeGraph) -> None:
        self.g = g
        by_file: dict[tuple[str, str], list[Node]] = defaultdict(list)
        for n in g.nodes.values():
            if n.kind in _BOX_KINDS and n.file:
                by_file[(n.repo, n.file)].append(n)
        self._by_file = by_file
        # An interface is the same thing as its implementation to a reader: IOrderService → OrderService.
        names: dict[tuple[str, str], list[str]] = defaultdict(list)
        for n in g.nodes.values():
            if n.kind == "cs_type":
                names[(n.repo, n.name)].append(n.id)
        self._impl: dict[str, str] = {}
        for (repo, name), ids in names.items():
            if re.match(r"^I[A-Z][a-z]", name):
                real = names.get((repo, name[1:]), [])
                if len(real) == 1:
                    for i in ids:
                        self._impl[i] = real[0]
        self._cache: dict[str, Optional[str]] = {}
        self.members: dict[str, list[str]] = defaultdict(list)
        for nid in g.nodes:
            b = self.box_of(nid)
            if b is not None:
                self.members[b].append(nid)
        self.out: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.inn: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        # Evidence behind each box-to-box link: how many code links, of which kinds, the weakest confidence among them
        # (below 1 = inferred, e.g. a URL matched to a route) and a few of the code links themselves.
        self.pairs: dict[tuple[str, str], list] = {}
        for e in g.edges():
            if e.kind == CONTAINS:
                continue
            a, b = self.box_of(e.src), self.box_of(e.dst)
            if a and b and a != b:
                self.out[a][b] += 1
                self.inn[b][a] += 1
                p = self.pairs.get((a, b))
                if p is None:
                    p = self.pairs[(a, b)] = [0, set(), 1.0, []]
                p[0] += 1
                p[1].add(e.kind)
                p[2] = min(p[2], e.confidence)
                if len(p[3]) < MAX_SAMPLES:
                    p[3].append((e.src, e.dst, e.kind))
        # Test code is never drawn as part of a feature; it is listed as what covers the drawn units.
        self.tests = sorted(n.id for n in g.nodes.values() if n.kind in _BOX_KINDS and is_test(n))
        self.unresolved: dict[str, int] = defaultdict(int)
        for r in g.resolutions.values():
            if r.dst is None and r.ref.kind in _RELEVANT_UNRESOLVED:
                b = self.box_of(r.ref.src)
                if b is not None:
                    self.unresolved[b] += 1

    def box_of(self, nid: str) -> Optional[str]:
        if nid in self._cache:
            return self._cache[nid]
        n = self.g.nodes.get(nid)
        box: Optional[str] = None
        if n is not None:
            if n.kind in _BOX_KINDS:
                box = n.id
            elif n.kind in _FILE_MEMBERS:
                box = self._in_file(n)
            else:
                cur, hops = n, 0
                while cur is not None and cur.kind not in _BOX_KINDS and hops < 6:
                    cur = self.g.parent(cur.id)
                    hops += 1
                if cur is not None and cur.kind in _BOX_KINDS:
                    box = cur.id
        box = self._impl.get(box, box) if box else box
        self._cache[nid] = box
        return box

    def _in_file(self, n: Node) -> Optional[str]:
        same = self._by_file.get((n.repo, n.file), [])
        if n.kind == "ng_template" and not same:
            same = self._by_file.get((n.repo, re.sub(r"\.html$", ".ts", n.file)), [])
        for cand in same:
            if cand.kind in ("ts_class", "cs_type") and cand.name.endswith(("Component", "Controller", "Service")):
                return cand.id
        return same[0].id if same else None


_INDEX: "weakref.WeakKeyDictionary[KnowledgeGraph, _Index]" = weakref.WeakKeyDictionary()


def _index(g: KnowledgeGraph) -> _Index:
    idx = _INDEX.get(g)
    if idx is None:
        idx = _INDEX[g] = _Index(g)
    return idx


# Things a person would call a feature come first; plain helper classes last.
_PRIORITY = {"Screen": 0, "API": 1, "Table": 2, "Stored procedure": 3, "View": 4, "Service": 5, "App service": 5,
             "Function": 6, "Trigger": 6, "Data access": 7, "App code": 8, "Service code": 8}


def is_test(n: Node) -> bool:
    """Test code (a *.spec.ts or *Tests.cs file, or a type the indexer marked as a test)."""
    return bool(n.attrs.get("is_test")) or (bool(n.file) and is_test_path(n.file))


def _hidden(n: Node) -> str:
    """'' when shown, 'shape' when bridged over, 'noise' when dropped."""
    if is_test(n):
        return "noise"     # a test that uses a screen is not a feature that depends on it
    if n.kind in _SHAPE_KINDS:
        return "shape"
    if n.kind == "cs_type":
        if _SHAPE_NAME.search(n.name) or re.match(r"^I[A-Z][a-z]", n.name):
            return "shape"
    if n.kind == "ts_class" and _SHAPE_NAME.search(n.name):
        return "shape"
    if n.kind in ("ts_class", "cs_type") and _NOISE_NAME.search(n.name):
        return "noise"
    return ""




def _typo_allowance(word: str) -> int:
    """How many letters a word may be off by: none for short words (too many false hits), one for 4-6, two for longer."""
    return 0 if len(word) < 4 else 1 if len(word) < 7 else 2


def typo_distance(a: str, b: str, limit: int) -> int:
    """Edit distance counting a swap of two neighbouring letters as one edit; anything above `limit` is `limit + 1`."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2: list[int] = []
    prev = list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return min(prev[-1], limit + 1)


def _close_words(word: str, vocab: Iterable[str]) -> set[str]:
    """Words in `vocab` that `word` is a typo of: the whole word, or its start when the word is still being typed."""
    k = _typo_allowance(word)
    if not k:
        return set()
    out = set()
    for t in vocab:
        if t[:1] != word[:1] and t[:2][::-1] != word[:2]:
            continue   # a typo in the first letter is rare, and checking it would make every search slow
        if typo_distance(word, t, k) <= k or (len(t) > len(word) and typo_distance(word, t[:len(word)], k) <= k):
            out.add(t)
    return out


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w]


def search_features(g: KnowledgeGraph, query: str, limit: int = 30, dev: bool = False,
                    aliases: Optional[dict[str, str]] = None) -> list[tuple[Node, int]]:
    """Boxes whose name or file matches every word of the search, with a score (0 best). A match found only through an
    endpoint or a file path scores 2: it says little about the box itself, so it is never used as a default.

    `aliases` are other names of a box (the AI-written or team-edited product names), searched like its code name.
    A search word that matches nothing as typed is treated as a typo of the closest words (`mutli` → multi); a match
    that needed this scores at least 1, so it never outranks an exact one."""
    words = [w for w in re.split(r"[\s_\-./]+", query.lower()) if w]
    if not words:
        return []
    idx = _index(g)
    aliases = {k: v for k, v in (aliases or {}).items() if k in g.nodes and v}
    cands: list[tuple[Node, str, str, str]] = []
    for n in g.nodes.values():
        if n.kind not in _SEARCHABLE or _hidden(n):
            continue
        if n.kind != "api_endpoint" and not is_displayed(n, dev):
            continue
        cands.append((n, n.name.lower().replace("_", " "), " ".join(_SPLIT.split(n.name)).lower(), n.file.lower()))
    alias_low = {k: v.lower() for k, v in aliases.items()}

    # typo fallback, per word: only for a word that appears nowhere as typed
    fuzzy: dict[str, set[str]] = {}
    for w in dict.fromkeys(words):
        if any(w in p or w in sp for _, p, sp, _f in cands) or any(w in a for a in alias_low.values()):
            continue
        vocab = {t for _, _p, sp, _f in cands for t in _words(sp)} | {t for a in alias_low.values() for t in _words(a)}
        fuzzy[w] = _close_words(w, vocab)

    def hit(w: str, text: str, toks: list[str]) -> Optional[bool]:
        """True = matched as typed, False = matched as a typo, None = no match."""
        if w in text:
            return True
        if w in fuzzy and any(t in fuzzy[w] for t in toks):
            return False
        return None

    scored: dict[str, tuple[int, int, int]] = {}

    def offer(box: str, score: int) -> None:
        bn = g.nodes[box]
        if _hidden(bn) or not is_displayed(bn, dev):
            return
        cand = (score, _PRIORITY.get(kind_label(bn), 9), len(bn.name))
        if box not in scored or cand < scored[box]:
            scored[box] = cand

    for n, plain, spaced, path in cands:
        toks = _words(spaced)
        name_hits = [hit(w, plain + " " + spaced, toks) for w in words]
        if all(h is not None for h in name_hits):
            score = 0 if all(w in plain.split()[-1] or w == plain for w in words) else 1
            if not all(name_hits):
                score = max(score, 1)
        elif all(h is not None or w in path for h, w in zip(name_hits, words)):
            score = 2
        else:
            continue
        if n.kind == "api_endpoint":
            score = 2
        box = idx.box_of(n.id)
        if box is not None:
            offer(box, score)

    for box, a in alias_low.items():   # the product name: whole words count as exact, parts of words as a match
        toks = _words(a)
        hits = [hit(w, a, toks) for w in words]
        if not all(h is not None for h in hits):
            continue
        b = idx.box_of(box) or box
        exact = all(hits) and (" ".join(words) == " ".join(toks) or all(w in toks for w in words))
        offer(b, 0 if exact else 1)

    ordered = sorted(scored, key=lambda b: (scored[b], g.nodes[b].name))
    return [(g.nodes[b], scored[b][0]) for b in ordered[:limit]]


def _neighbours(idx: _Index, box: str, side: str, dev: bool = False) -> dict[str, int]:
    """Displayed boxes linked to `box` on one side ("up": who uses it, "down": what it uses). Anything not displayed
    (procedures, views, internal services, data shapes) is looked through, unless it is shared by many."""
    g = idx.g
    table = idx.inn if side == "up" else idx.out
    found: dict[str, int] = {}
    seen = {box}
    frontier = [(box, 1)]
    for _ in range(MAX_BRIDGE_HOPS):
        nxt = []
        for cur, w in frontier:
            for nb, cnt in table.get(cur, {}).items():
                if nb in seen:
                    continue
                seen.add(nb)
                node = g.nodes[nb]
                if _hidden(node) == "noise":
                    continue
                if is_displayed(node, dev) and not _hidden(node):
                    found[nb] = found.get(nb, 0) + cnt
                elif len(table.get(nb, ())) <= HUB_FAN_IN and len(nxt) < MAX_BRIDGE_FRONTIER:
                    nxt.append((nb, cnt))   # look through it
        frontier = nxt
        if not frontier:
            break
    return found


def feature_map(g: KnowledgeGraph, start_ids: Iterable[str], depth: int = 3, direction: str = "both", dev: bool = False) -> dict:
    idx = _index(g)
    direction = direction if direction in ("both", "up", "down") else "both"
    depth = max(1, min(int(depth), 5))
    starts = [b for b in dict.fromkeys(idx.box_of(i) for i in start_ids) if b]
    start_set = set(starts)

    popular: dict[str, int] = {}
    shared: dict[str, str] = {}

    def is_hub(b: str) -> bool:
        """Used all over the app (a logger, an auth service, a shared grid): not part of any one feature."""
        if b in start_set:
            return False
        n = g.nodes[b]
        if kind_label(n) == "Screen" and len(idx.inn.get(b, ())) <= HUB_FAN_IN:
            return False
        if b not in popular:
            popular[b] = len(_neighbours(idx, b, "up", dev))
        hub = popular[b] > HUB_DEPENDENTS or (n.repo != "database" and len(idx.inn.get(b, ())) > HUB_FAN_IN)
        if hub:
            shared[b] = n.name if dev else humanize(n.name)
        return hub

    depth_of: dict[str, int] = {b: 0 for b in starts}
    sides: dict[str, set[str]] = defaultdict(set)     # "up": depends on the searched units; "down": they depend on it
    truncated = False
    for side in ("up", "down"):
        if direction not in ("both", side):
            continue
        seen = set(starts)
        frontier = list(starts)
        for d in range(1, depth + 1):
            nxt: list[str] = []
            for cur in frontier:
                nbs = _neighbours(idx, cur, side, dev)
                ranked = sorted(nbs, key=lambda b: -nbs[b])
                if len(ranked) > MAX_FANOUT:
                    truncated = True
                for nb in ranked[:MAX_FANOUT]:
                    if nb in seen or is_hub(nb):
                        continue
                    seen.add(nb)
                    depth_of[nb] = min(depth_of.get(nb, 99), d)
                    sides[nb].add(side)
                    nxt.append(nb)
            frontier = nxt
            if not frontier:
                break

    boxes_all = list(depth_of)
    links: set[tuple[str, str]] = set()
    inset = set(boxes_all)
    for a in boxes_all:
        for b in _neighbours(idx, a, "down", dev):
            if b in inset and b != a:
                links.add((a, b))
    degree: dict[str, int] = defaultdict(int)
    for a, b in links:
        degree[a] += 1
        degree[b] += 1
    rest = sorted((b for b in boxes_all if b not in start_set), key=lambda b: (depth_of[b], -degree[b], b))
    cap = MAX_BOXES_DEV if dev else MAX_BOXES
    keep = list(starts) + rest[:cap]
    dropped = rest[cap:]
    keep_set = set(keep)
    more: dict[str, int] = defaultdict(int)
    for b in dropped:
        more[_LANE_OF_REPO.get(g.nodes[b].repo, "services")] += 1

    boxes = []
    for b in keep:
        n = g.nodes[b]
        parts = _parts(g, idx, b)
        s = sides.get(b, set())
        boxes.append({
            "id": b, "label": n.name if dev else humanize(n.name), "kind": display_kind(n, dev), "lane": _LANE_OF_REPO.get(n.repo, "services"),
            "layer": unit_layer(kind_label(n), n.repo),
            "technical": n.name, "repo": n.repo, "file": n.file, "line": n.line,
            "start": b in start_set, "depth": depth_of[b],
            "side": "start" if b in start_set else "both" if len(s) > 1 else next(iter(s), "down"),
            "parts": parts[:MAX_PARTS], "parts_more": max(0, len(parts) - MAX_PARTS),
            "unchecked": idx.unresolved.get(b, 0),
        })
    kept_links = [(a, b) for (a, b) in sorted(links) if a in keep_set and b in keep_set]
    return {
        "lanes": layers_used(x["layer"] for x in boxes) if dev else LANES, "boxes": boxes,
        "links": [_link_evidence(idx, a, b, dev) for a, b in kept_links],
        "more": dict(more), "shared": sorted(set(shared.values()))[:12], "unchecked": sum(b["unchecked"] for b in boxes),
        "truncated": truncated or bool(dropped), "direction": direction, "depth": depth, "dev": dev,
        "impact": _impact_summary(boxes), "tests": _covering_tests(g, idx, keep_set), "tests_total": len(idx.tests),
    }


# ── evidence: why two boxes are linked, which tests cover them, how far a change can reach ──

def _symbol(g: KnowledgeGraph, nid: str) -> str:
    """`OrderService.GetAsync` for a member, the plain name otherwise."""
    n = g.nodes.get(nid)
    if n is None:
        return nid
    if n.kind in ("cs_method", "cs_property", "cs_field", "ts_method", "ts_prop", "db_column") and "." not in n.name:
        owner = g.parent(nid)
        if owner is not None:
            return f"{owner.name.split('.')[-1]}.{n.name}"
    return n.name


def _bridge(idx: _Index, a: str, b: str, dev: bool) -> Optional[list[str]]:
    """The boxes between `a` and `b` that the map looks through (procedures, repositories, data shapes), as a path."""
    g = idx.g
    prev: dict[str, Optional[str]] = {a: None}
    frontier = [a]
    for _ in range(MAX_BRIDGE_HOPS):
        nxt: list[str] = []
        for cur in frontier:
            for nb in idx.out.get(cur, ()):
                if nb in prev:
                    continue
                prev[nb] = cur
                if nb == b:
                    path = [b]
                    while prev[path[-1]] is not None:
                        path.append(prev[path[-1]])
                    return path[::-1]
                node = g.nodes[nb]
                if _hidden(node) == "noise" or (is_displayed(node, dev) and not _hidden(node)):
                    continue        # shown boxes are links of their own, not something to look through
                if len(idx.out.get(nb, ())) <= HUB_FAN_IN:
                    nxt.append(nb)
        frontier = nxt[:MAX_BRIDGE_FRONTIER]
        if not frontier:
            break
    return None


def _link_evidence(idx: _Index, a: str, b: str, dev: bool) -> dict:
    """A link between two drawn boxes with the code behind it. `inferred` marks links that rest on a match the scan
    could not prove (a URL matched to a route, a column name matched in dynamic SQL)."""
    g = idx.g
    path = [a, b] if (a, b) in idx.pairs else (_bridge(idx, a, b, dev) or [a, b])
    hops = [idx.pairs[(x, y)] for x, y in zip(path, path[1:]) if (x, y) in idx.pairs]
    kinds = sorted({k for h in hops for k in h[1]})
    conf = min((h[2] for h in hops), default=1.0)
    raw = (hops[0][3] if hops else []) + ([s for s in hops[-1][3] if len(hops) > 1] if hops else [])
    samples = []
    for src, dst, kind in raw[:MAX_SAMPLES]:
        n = g.nodes.get(src)
        samples.append({"from": _symbol(g, src), "to": _symbol(g, dst), "kind": kind,
                        "file": n.file if n else "", "line": n.line if n else 0})
    return {"source": a, "target": b, "kinds": kinds, "count": hops[0][0] if hops else 0,
            "confidence": round(conf, 2), "inferred": conf < 1.0,
            "via": [g.nodes[x].name for x in path[1:-1]], "samples": samples}


def _impact_summary(boxes: list[dict]) -> dict:
    """How far a change to the searched units can reach: the units above them (they break if it changes), by layer."""
    up = [b for b in boxes if b["side"] in ("up", "both")]
    down = [b for b in boxes if b["side"] in ("down", "both")]
    by_layer: dict[str, int] = defaultdict(int)
    for b in up:
        by_layer[b["layer"]] += 1
    screens = by_layer.get("screen", 0)
    level = ("high" if screens >= 5 or len(up) >= 12 else "medium" if len(up) >= 3 else "low" if up else "none")
    return {"up": len(up), "down": len(down), "up_by_layer": dict(by_layer), "risk": level}


def _covering_tests(g: KnowledgeGraph, idx: _Index, drawn: set[str]) -> list[dict]:
    """Test classes that use a drawn unit directly: the tests to run before merging."""
    out = []
    for t in idx.tests:
        covers = sorted(b for b in idx.out.get(t, ()) if b in drawn)
        if covers:
            n = g.nodes[t]
            out.append({"id": t, "name": n.name, "file": n.file, "line": n.line, "covers": covers})
    return out


def _parts(g: KnowledgeGraph, idx: _Index, box: str) -> list[str]:
    """What the box is made of, in plain words: endpoints of an API, columns of a table, methods otherwise."""
    kinds = {"api_endpoint": 0, "db_column": 1, "cs_method": 2, "ts_method": 2}
    items = sorted(((kinds[g.nodes[m].kind], g.nodes[m].name) for m in idx.members.get(box, ())
                    if g.nodes[m].kind in kinds))
    first = items[0][0] if items else 0
    return [name.split(".", 1)[-1] if first != 0 else name for k, name in items if k == first]


def _node_info(g: KnowledgeGraph, idx: _Index, b: str) -> dict:
    n = g.nodes[b]
    return {"id": b, "technical": n.name, "label": humanize(n.name), "kind": kind_label(n), "file": n.file, "line": n.line,
            "parts": _parts(g, idx, b)[:8]}


MAX_FEATURES = 24       # connected features listed
MAX_RIPPLE = 10         # features looked up through the direct dependents
MAX_CONSUMERS = 12      # reports, integrations and scripts that read or write the same data


def feature_dependencies(g: KnowledgeGraph, start_ids: Iterable[str], depth: int = 3) -> dict:
    """Feature-level view for product teams: which *other features* (screens) a feature touches or leans on.

    Layers are not shown. A feature is connected to the searched one when it
      - uses it directly ("direct"),
      - shares something it is built on, such as an API or a table ("shared"; `via` names the shared parts),
      - uses one of the direct dependents ("indirect"),
      - reads or writes the same data without a screen in front of it, such as a report, import or integration ("data"), or
      - is used by the searched feature itself ("relied": the searched feature depends on it).
    Shared plumbing (sign-in, logging, generic widgets) is set aside, as in the technical map.
    """
    idx = _index(g)
    depth = max(1, min(int(depth), 5))
    starts = [b for b in dict.fromkeys(idx.box_of(i) for i in start_ids) if b]
    start_set = set(starts)
    down = feature_map(g, starts, depth, "down", False)
    below = [b for b in down["boxes"] if not b["start"]]
    base = [b["id"] for b in below if b["lane"] != "screens"]          # what the feature is built on
    relied = [b["id"] for b in below if b["lane"] == "screens"]        # features it uses

    deps: dict[str, dict] = {}
    for src in list(starts) + base:
        for nb, cnt in _neighbours(idx, src, "up", False).items():
            if nb in start_set or nb in relied or kind_label(g.nodes[nb]) != "Screen":
                continue
            d = deps.setdefault(nb, {"direct": False, "via": {}, "weight": 0})
            if src in start_set:
                d["direct"] = True
            else:
                d["via"][src] = cnt
            d["weight"] += cnt

    # Other users of the same data that no screen sits in front of: report datasets, API write procedures, scripts and
    # APIs used from outside the app. They are features to a product team too (a report, an import, an integration).
    own = set(starts)
    frontier = list(starts)
    for _ in range(10):
        nxt = []
        for cur in frontier:
            for nb in idx.out.get(cur, ()):
                if nb in own or len(own) > 3000:
                    continue
                own.add(nb)
                if len(idx.inn.get(nb, ())) <= HUB_FAN_IN:     # shared plumbing is not part of this feature's own stack
                    nxt.append(nb)
        frontier = nxt
        if not frontier:
            break
    consumers: dict[str, dict[str, int]] = {}
    for b in set(base) | start_set:
        if b not in start_set and len(idx.inn.get(b, ())) > HUB_FAN_IN:
            continue    # read by dozens of procedures and classes (a features table, a permissions table): shared, links nothing
        for c, cnt in idx.inn.get(b, {}).items():
            n = g.nodes[c]
            if c in own or c in deps or c in relied or _hidden(n):
                continue
            if n.kind not in ("db_proc", "db_function", "db_view") and not (n.kind == "cs_type" and kind_label(n) == "API"):
                continue
            if any(kind_label(g.nodes[u]) == "Screen" for u in _neighbours(idx, c, "up", False)):
                continue    # a screen in front of it already represents it
            consumers.setdefault(c, {})[b] = cnt

    def level(d: dict) -> str:
        return "high" if d["direct"] or len(d["via"]) >= 3 else "medium" if len(d["via"]) == 2 else "low"

    ranked = sorted(deps, key=lambda b: (-(3 * deps[b]["direct"] + len(deps[b]["via"])), -deps[b]["weight"], g.nodes[b].name))
    shown = ranked[:MAX_FEATURES]
    features = []
    for b in shown:
        d = deps[b]
        features.append({**_node_info(g, idx, b), "relation": "direct" if d["direct"] else "shared", "level": level(d),
                         "score": 3 * d["direct"] + len(d["via"]), "via": list(d["via"]), "via_feature": None})
    taken = set(shown) | start_set | set(relied)
    for b in [x for x in shown if deps[x]["direct"]][:MAX_RIPPLE]:
        for nb in _neighbours(idx, b, "up", False):
            if nb in taken or kind_label(g.nodes[nb]) != "Screen" or len(features) >= MAX_FEATURES + MAX_RIPPLE:
                continue
            taken.add(nb)
            features.append({**_node_info(g, idx, nb), "relation": "indirect", "level": "low", "score": 0, "via": [], "via_feature": b})
    for c in sorted(consumers, key=lambda x: (-len(consumers[x]), g.nodes[x].name))[:MAX_CONSUMERS]:
        features.append({**_node_info(g, idx, c), "relation": "data", "level": "medium", "score": len(consumers[c]), "via": list(consumers[c]), "via_feature": None})
    for b in relied:
        features.append({**_node_info(g, idx, b), "relation": "relied", "level": "medium", "score": 0, "via": [], "via_feature": None})

    return {
        "starts": [_node_info(g, idx, b) for b in starts],
        "foundations": [_node_info(g, idx, b) for b in base][:12],
        "features": features,
        "shared": down["shared"], "depth": depth,
        "unchecked": sum(idx.unresolved.get(b, 0) for b in list(starts) + base),
        "truncated": len(ranked) > MAX_FEATURES,
    }


_REL_RANK = {"direct": 0, "data": 1, "shared": 2, "indirect": 3, "relied": 4}
_LEVEL_RANK = {"high": 0, "medium": 1, "low": 2}


def merge_duplicates(features: list[dict]) -> list[dict]:
    """Two code boxes can end up with the same plain name (two screens both called "Cap plan summary"). A product reader
    sees one feature, so they are merged: the strongest connection wins and the shared parts are combined. Links that
    pointed at a merged-away box are redirected to the one kept."""
    kept: dict[str, dict] = {}
    alias: dict[str, str] = {}
    out: list[dict] = []
    for f in features:
        key = " ".join(f["label"].lower().split())
        k = kept.get(key)
        if k is None:
            kept[key] = f
            out.append(f)
            continue
        alias[f["id"]] = k["id"]
        k["via"] = list(dict.fromkeys(k["via"] + f["via"]))
        k["score"] = max(k["score"], f["score"])
        if _REL_RANK[f["relation"]] < _REL_RANK[k["relation"]]:
            k["relation"] = f["relation"]
        if _LEVEL_RANK[f["level"]] < _LEVEL_RANK[k["level"]]:
            k["level"] = f["level"]
    for f in out:
        if f.get("via_feature") in alias:
            f["via_feature"] = alias[f["via_feature"]]
    return out
