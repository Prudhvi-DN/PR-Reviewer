"""Defect-risk score (0-100) with human-readable reasons.

Combines what the graph found (breakages, blast radius) with signals that
predict defects historically: churn, bug-fix hotspots, missing tests, and
sensitive areas. Weights are deliberately simple and transparent.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Optional

from ..gitio import GitRepo
from ..graph.model import KnowledgeGraph
from .changeset import ChangeSet
from .diff import NodeChange
from .impact import Impact
from .rules import Finding

_LAYER = {"webapp": "Angular app", "webapi": "Web API", "database": "database", "devdb": "dev database"}
_FIX = re.compile(r"\b(fix|fixes|fixed|bug|hotfix|defect|regression|issue|patch|revert)\b", re.I)
_SENSITIVE = re.compile(r"(auth|login|token|password|permission|role|security|payment|invoice|billing|tax|"
                        r"encrypt|secret|pii|gdpr)", re.I)


@dataclass
class RiskFactor:
    name: str
    points: float
    detail: str


@dataclass
class Risk:
    score: int
    level: str
    factors: list[RiskFactor] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"score": self.score, "level": self.level,
                "factors": [{"name": f.name, "points": round(f.points, 1), "detail": f.detail} for f in self.factors]}


# Categories whose critical/high knowledge-graph findings block a merge (the review document's "To fix" list).
BLOCKING_CATEGORIES = frozenset({"security", "breaking-change", "blocker", "migration-risk", "contract"})
# The score never contradicts the verdict: a blocking finding means at least "high", a medium one at least "medium".
FLOOR_BLOCKING = 60
FLOOR_MEDIUM = 30


def level_for(score: int) -> str:
    return "critical" if score >= 75 else "high" if score >= 50 else "medium" if score >= 25 else "low"


def score_risk(cs: ChangeSet, findings: list[Finding], impact: Impact, changes: dict[str, NodeChange],
               g1: KnowledgeGraph, repo: Optional[GitRepo], history_days: int = 180, history_ref: str = "HEAD") -> Risk:
    factors: list[RiskFactor] = []

    def add(name: str, pts: float, detail: str) -> None:
        if pts > 0:
            factors.append(RiskFactor(name, pts, detail))

    graph_findings = [f for f in findings if f.source == "graph"]
    sev = {s: sum(1 for f in graph_findings if f.severity == s) for s in ("critical", "high", "medium")}
    add("Knowledge-graph findings",
        min(50, sev["critical"] * 35) + min(30, sev["high"] * 15) + min(10, sev["medium"] * 4),
        f"{sev['critical']} critical, {sev['high']} high, {sev['medium']} medium finding(s)")

    ai = [f for f in findings if f.source == "llm" and f.category in ("security", "blocker")]
    ai_pts = sum({"critical": 20, "high": 12, "medium": 5, "low": 1}.get(f.severity, 0) for f in ai)
    add("AI review findings", min(30, ai_pts),
        f"{sum(f.category == 'security' for f in ai)} security issue(s), {sum(f.category == 'blocker' for f in ai)} blocker(s)")

    outside = impact.outside({cs.role: cs.paths})
    files = {(i.node.repo, i.node.file) for i in outside}
    other_repos = {i.node.repo for i in outside} - {cs.role}
    add("Blast radius", min(15, 4 * math.log2(1 + len(files))) + (5 if other_repos else 0),
        f"{len(files)} file{'' if len(files) == 1 else 's'} outside the change depend{'s' if len(files) == 1 else ''} on it, directly or through other code"
        + (f"; reaches the {', '.join(sorted(_LAYER.get(r, r) for r in other_repos))}" if other_repos else ""))

    lines = cs.lines_changed
    add("Change size", 10 if lines > 500 else 6 if lines > 200 else 3 if lines > 50 else 0,
        f"{lines} line{'' if lines == 1 else 's'} changed in {len(cs.files)} file{'' if len(cs.files) == 1 else 's'}")

    if repo is not None:
        hot = []
        for f in cs.files:
            if f.status == "added":
                continue
            fixes = sum(1 for s in repo.commit_subjects(f.old_path or f.path, history_days, history_ref) if _FIX.search(s))
            if fixes:
                hot.append((fixes, f.path))
        hot.sort(reverse=True)
        total = sum(n for n, _ in hot)
        add("Defect history", min(12, total * 2),
            ", ".join(f"{p} ({n} fix commit(s))" for n, p in hot[:3]) + f" in the last {history_days} days")

    touched = [c for c in changes.values() if c.change != "added" and c.node.kind in ("cs_method", "ts_method", "cs_type", "ts_class")
               and c.node.repo == cs.role]
    if touched:
        tested = 0
        for c in touched:
            n = g1.nodes.get(c.id)
            if n is None:
                continue
            if any(_is_test(g1, e.src) for e in g1.in_edges(c.id)) or any(
                    _is_test(g1, e.src) for p in [g1.parent(c.id)] if p for e in g1.in_edges(p.id)):
                tested += 1
        untested = len(touched) - tested
        if untested:
            add("Test coverage", min(8, untested * 2), f"{untested} of {len(touched)} changed method(s) or class(es) "
                                                       f"have no test referencing them")

    sensitive = sorted({f.path for f in cs.files if _SENSITIVE.search(f.path)})
    add("Sensitive area", 5 if sensitive else 0, ", ".join(sensitive[:3]))

    total = sum(f.points for f in factors)
    blocking = [f for f in graph_findings if f.severity in ("critical", "high") and f.category in BLOCKING_CATEGORIES
                and not f.pending]
    notable = [f for f in graph_findings if f.severity in ("critical", "high", "medium") and not f.pending]
    floor, why = 0, ""
    if blocking:
        floor, why = FLOOR_BLOCKING, (f"{len(blocking)} blocking knowledge-graph finding(s) "
                                      f"({', '.join(sorted({f.severity for f in blocking}))}) set the risk to at least high")
    elif notable:
        floor, why = FLOOR_MEDIUM, f"{len(notable)} knowledge-graph finding(s) to verify set the risk to at least medium"
    if total < floor:
        add("Severity floor", floor - total, why)
        total = floor
    score = int(min(100, round(total)))
    factors.sort(key=lambda f: -f.points)
    return Risk(score, level_for(score), factors)


def _is_test(g: KnowledgeGraph, nid: str) -> bool:
    n = g.nodes.get(nid)
    if n is None:
        return False
    if n.attrs.get("is_test"):
        return True
    p = g.parent(nid)
    return bool(p and p.attrs.get("is_test"))
