"""Workflows: the named features a product team talks about ("ACFD", "Planner", "Employee roster").

The code graph knows screens, APIs, procedures and tables, not features. A small catalog (`features.json`) names each
workflow and says which parts of the code belong to it, by name and by folder. From that this module works out how the
workflows depend on each other, so a product team can ask "does changing ACFD affect any other workflow?" without ever
seeing a screen, an API or a table.

Two workflows are connected when
  - one uses something that belongs to the other ("uses it": a screen embedding the other's screen, a report reading the
    other's table), in one direction or both ("depend on each other"), or
  - both lean on the same data that belongs to neither ("shares data with it").
Shared plumbing (sign-in, logging, generic widgets, data used by most workflows) is not a connection.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Optional

from ..graph.model import KnowledgeGraph
from .feature_map import (HUB_FAN_IN, _BOX_KINDS, _hidden, _index, _parts, humanize, kind_label)

MAX_SHARERS = 4          # a thing used by more workflows than this is plumbing, not a link between two of them
MAX_VIA = 6              # shared items named per connection
MIN_LINK = 2             # distinct parts of the other workflow that must be used before it counts as a dependency
MIN_SHARED = 2           # distinct shared data items before two workflows count as sharing data
RISK_HIGH = 5            # features that use this one: this many or more is a high chance a change breaks something
RISK_MEDIUM = 2
KEY_DATA = 8             # what a workflow "holds": its busiest tables, named for the notes

_REQUIRED = ("id", "name")


def load_catalog(*paths: Path) -> list[dict]:
    """The catalog from the first file that exists. Entries missing an id or a name are skipped."""
    for p in paths:
        try:
            raw = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        items = raw.get("workflows") if isinstance(raw, dict) else raw
        out = []
        for it in items or []:
            if isinstance(it, dict) and all(it.get(k) for k in _REQUIRED):
                m = it.get("match") or {}
                out.append({
                    "id": str(it["id"]), "name": str(it["name"]), "summary": str(it.get("summary", "")),
                    "aliases": [str(a) for a in it.get("aliases", [])],
                    "names": [s.lower() for s in m.get("names", [])], "paths": [s.lower() for s in m.get("paths", [])],
                    "exclude": [s.lower() for s in m.get("exclude", [])],
                })
        if out:
            return out
    return []


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def match_scores(g: KnowledgeGraph, wf: dict) -> dict[str, int]:
    """Boxes (screens, services, procedures, tables ...) whose name or folder matches the workflow, each with how specific
    the match is (the length of the longest matching token). A part that two workflows both match goes to the more
    specific one, so "PlannerRollup" belongs to Rollup, not to Planner."""
    idx = _index(g)
    names, paths, skip = [_norm(x) for x in wf["names"]], wf["paths"], [_norm(x) for x in wf["exclude"]]
    out: dict[str, int] = {}
    for n in g.nodes.values():
        if n.kind not in _BOX_KINDS or idx.box_of(n.id) != n.id or _hidden(n) == "noise":
            continue
        nm, fp = _norm(n.name), (n.file or "").lower().replace("\\", "/")
        if skip and any(x in nm for x in skip):
            continue
        # a name that says what the part is beats the folder it happens to sit in
        best = max([1000 + len(t) for t in names if t and t in nm] + [len(p) for p in paths if p in fp] + [0])
        if best:
            out[n.id] = best
    return out


def members(g: KnowledgeGraph, wf: dict) -> set[str]:
    return set(match_scores(g, wf))


class Catalog:
    """Members and cross-workflow links for a catalog, computed once per graph."""

    def __init__(self, g: KnowledgeGraph, catalog: list[dict]) -> None:
        self.g, self.idx, self.catalog = g, _index(g), catalog
        self.by_id = {w["id"]: w for w in catalog}
        scores = {w["id"]: match_scores(g, w) for w in catalog}
        order = {w["id"]: i for i, w in enumerate(catalog)}
        best: dict[str, tuple[int, int, str]] = {}
        for wid, sc in scores.items():
            for b, v in sc.items():
                cand = (v, -order[wid], wid)
                if b not in best or cand > best[b]:
                    best[b] = cand
        self.members = {w["id"]: {b for b, c in best.items() if c[2] == w["id"]} for w in catalog}
        self.owner = {b: c[2] for b, c in best.items()}
        # what each workflow uses directly, as {part: how many of the workflow's parts use it}; only parts a person could
        # name (screens, APIs, tables), and not the workflow's own
        self._reach: dict[str, dict[str, int]] = {}
        for wid, ms in self.members.items():
            reach: dict[str, int] = defaultdict(int)
            for a in ms:
                for b in self.idx.out.get(a, {}):
                    if b not in ms and self._shown(b):
                        reach[b] += 1
            self._reach[wid] = dict(reach)

    def _shown(self, b: str) -> bool:
        """Worth naming in a note: a table, an API or a screen."""
        return kind_label(self.g.nodes[b]) in ("Table", "API", "Screen") or self.g.nodes[b].kind == "db_table"

    def uses(self, a: str, b: str) -> tuple[int, list[str]]:
        """How much workflow `a` uses of workflow `b`, and which parts of `b` it touches."""
        ids = {x: c for x, c in self._reach[a].items() if x in self.members[b] and x not in self.members[a]}
        shown = sorted(ids, key=lambda x: (self.g.nodes[x].kind != "db_table", -ids[x], self.g.nodes[x].name))
        return len(ids), shown[:MAX_VIA]

    def shared(self, a: str, b: str) -> list[str]:
        """Data both workflows lean on that belongs to neither."""
        common = set(self._reach[a]) & set(self._reach[b])
        out = []
        for x in common:
            if x in self.members[a] or x in self.members[b] or not self._shown(x):
                continue
            if len(self.idx.inn.get(x, ())) > HUB_FAN_IN:
                continue
            users = sum(1 for w in self.catalog if x in self._reach[w["id"]])
            if users <= MAX_SHARERS and self.g.nodes[x].kind == "db_table":
                out.append(x)
        return sorted(out, key=lambda x: self.g.nodes[x].name)[:MAX_VIA]

    def relation(self, a: str, b: str) -> Optional[dict]:
        """How workflow `b` is connected to the chosen workflow `a`, or None."""
        b_uses_a, via_a = self.uses(b, a)
        a_uses_b, via_b = self.uses(a, b)
        shared = self.shared(a, b)
        if b_uses_a >= MIN_LINK and a_uses_b >= MIN_LINK:
            return {"relation": "mutual", "weight": b_uses_a + a_uses_b, "via": list(dict.fromkeys(via_a + via_b))[:MAX_VIA]}
        if b_uses_a >= MIN_LINK:
            return {"relation": "direct", "weight": b_uses_a, "via": via_a}
        if a_uses_b >= MIN_LINK:
            return {"relation": "relied", "weight": a_uses_b, "via": via_b}
        if len(shared) >= MIN_SHARED:
            return {"relation": "shared", "weight": len(shared), "via": shared}
        return None


def _level(rel: dict) -> str:
    if rel["relation"] in ("mutual", "direct"):
        return "high" if rel["weight"] >= 3 else "medium"
    if rel["relation"] == "relied":
        return "medium"
    return "medium" if rel["weight"] >= 2 else "low"


def _screens(c: Catalog, wid: str, limit: int = 8) -> list[str]:
    g = c.g
    names = sorted({humanize(g.nodes[b].name) for b in c.members[wid] if kind_label(g.nodes[b]) == "Screen"})
    return names[:limit]


def workflow_impact(c: Catalog, wid: str) -> dict:
    """The chosen workflow and the other workflows connected to it, in the shape the product page already draws."""
    wf = c.by_id[wid]
    g, idx = c.g, c.idx
    feats, items = [], {}
    for other in c.catalog:
        if other["id"] == wid:
            continue
        rel = c.relation(wid, other["id"])
        if not rel:
            continue
        for b in rel["via"]:
            items[b] = {"id": b, "technical": g.nodes[b].name, "label": humanize(g.nodes[b].name), "kind": kind_label(g.nodes[b]),
                        "file": g.nodes[b].file, "line": g.nodes[b].line, "parts": _parts(g, idx, b)[:8]}
        feats.append({"id": other["id"], "technical": other["id"], "label": other["name"], "kind": "Workflow", "file": "", "line": 0,
                      "parts": _screens(c, other["id"], 6), "relation": rel["relation"], "level": _level(rel), "score": rel["weight"],
                      "via": rel["via"], "via_feature": None, "summary": other["summary"]})
    order = {"mutual": 0, "direct": 1, "shared": 2, "relied": 3}
    feats.sort(key=lambda f: (order[f["relation"]], -f["score"], f["label"]))
    tables = [b for b in c.members[wid] if g.nodes[b].kind == "db_table"]
    tables.sort(key=lambda b: (-len(idx.inn.get(b, ())), g.nodes[b].name))
    found = [{"id": b, "technical": g.nodes[b].name, "label": humanize(g.nodes[b].name), "kind": "Table", "file": g.nodes[b].file, "line": g.nodes[b].line,
              "parts": _parts(g, idx, b)[:8]} for b in tables[:KEY_DATA]]
    start = {"id": wid, "technical": wid, "label": wf["name"], "kind": "Workflow", "file": "", "line": 0, "parts": _screens(c, wid), "summary": wf["summary"],
             "risk": risk_of(c, wid)}
    return {"starts": [start], "foundations": found, "features": feats, "items": list(items.values()), "shared": [], "depth": 1,
            "unchecked": sum(idx.unresolved.get(b, 0) for b in c.members[wid]), "truncated": False, "workflow": True,
            "size": {"parts": len(c.members[wid]), "screens": len(_screens(c, wid, 999))}}


def risk_of(c: Catalog, wid: str) -> dict:
    """How likely a change to this workflow is to break another: by how many other workflows use it."""
    users = []
    for w in c.catalog:
        if w["id"] == wid:
            continue
        n, _ = c.uses(w["id"], wid)
        if n >= MIN_LINK:
            users.append((n, w["name"]))
    users.sort(key=lambda x: (-x[0], x[1]))
    level = "high" if len(users) >= RISK_HIGH else "medium" if len(users) >= RISK_MEDIUM else "low" if users else "none"
    relies = sum(1 for w in c.catalog if w["id"] != wid and c.uses(wid, w["id"])[0] >= MIN_LINK)
    return {"level": level, "dependents": len(users), "used_by": [name for _, name in users], "relies_on": relies}


def overview(c: Catalog) -> dict:
    """Every workflow and how they connect: the picture of the whole product."""
    nodes = [{"id": w["id"], "name": w["name"], "summary": w["summary"], "aliases": w["aliases"], "parts": len(c.members[w["id"]]),
              "screens": _screens(c, w["id"], 4), "risk": risk_of(c, w["id"])} for w in c.catalog]
    edges = []
    ids = [w["id"] for w in c.catalog]
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            ab, _ = c.uses(a, b)
            ba, _ = c.uses(b, a)
            sh = c.shared(a, b)
            if ab >= MIN_LINK or ba >= MIN_LINK:
                edges.append({"source": a, "target": b, "kind": "mutual" if ab >= MIN_LINK and ba >= MIN_LINK else "uses", "from": a if ab >= MIN_LINK and ba < MIN_LINK else b if ba >= MIN_LINK and ab < MIN_LINK else None,
                              "weight": ab + ba})
            elif len(sh) >= MIN_SHARED:
                edges.append({"source": a, "target": b, "kind": "shared", "from": None, "weight": len(sh)})
    return {"workflows": nodes, "edges": edges}
