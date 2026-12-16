"""The review document: one structured model that every output is rendered from
(PR summary comment, inline comments, HTML report, web UI).

Issues are written so a developer, or an AI coding assistant given the comment, can
resolve them without extra context: exact location and names, the problem, its impact,
the affected areas found by the knowledge graph, and the expected end state.
"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Callable, Optional

from ..analysis.engine import ReviewResult
from ..analysis.risk import BLOCKING_CATEGORIES
from ..analysis.rules import Finding
from ..config import severity_rank

LinkFn = Callable[[str, str, int], Optional[str]]

LAYER = {"webapp": "Angular app", "webapi": "Web API", "database": "Database", "devdb": "Dev database"}
CATEGORY = {
    "security": "Security",
    "breaking-change": "Breaking change",
    "blocker": "Defect",
    "contract": "Contract change",
    "migration-risk": "Database migration",
    "regression-risk": "Regression risk",
    "companion": "Companion pull request",
}
SOURCE = {"graph": "Knowledge graph", "llm": "AI review"}
VERDICT_CHANGES = "Changes required"
VERDICT_REVIEW = "Review recommended"
VERDICT_OK = "No blocking issues found"
VERDICT_WAITING = "Awaiting companion changes"


_UNKNOWN_URL = re.compile(r"^[A-Z]+ \?$")   # an HTTP call whose URL could not be worked out, e.g. "GET ?"


def _n(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{4,}", text.lower()))


_DOTTED = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*){1,}\b")


def _names(text: str) -> set[str]:
    """Qualified names (`App.CpAttritionType.Code`, `FormulaViewModel.Version`), lower-case, file names excluded."""
    return {n.lower() for n in _DOTTED.findall(text or "") if not re.search(r"\.(cs|ts|sql|html|json)$", n, re.I)}


def _duplicate_of_graph(ai: Finding, graph: list[Finding]) -> bool:
    """AI items that restate something the knowledge graph already reported precisely."""
    ai_names = _names(ai.title + " " + ai.message)
    for g in graph:
        g_names = _names(g.title)
        if g_names and ai_names & g_names and (not ai.file or ai.file == g.file) and (
                not ai.file or abs((ai.line or 0) - (g.line or 0)) <= 3):
            return True     # same object, same place (or the AI gave no place): the same issue
    for g in graph:
        if ai.category == "security" and g.category == "security" and ai.file and ai.file == g.file:
            return True
        if ai.file and ai.file == g.file and abs((ai.line or 0) - (g.line or 0)) <= 3:
            wa, wg = _words(ai.title + " " + ai.message), _words(g.title + " " + g.message)
            if len(wa & wg) / max(1, min(len(wa), len(wg))) >= 0.3:
                return True
    return False


def _affected(f: Finding, link: Optional[LinkFn]) -> list[dict]:
    out = []
    for e in f.evidence:
        if not e.name or _UNKNOWN_URL.match(e.name):
            continue
        if not e.repo and not e.file:  # AI-provided free text
            out.append({"layer": "", "name": e.name, "file": "", "line": 0, "note": "", "url": None})
            continue
        if e.repo == f.repo and e.file == f.file and e.line == f.line:
            continue  # the finding's own location
        out.append({"layer": LAYER.get(e.repo, e.repo), "repo": e.repo, "name": e.name, "file": e.file,
                    "line": e.line, "note": e.note,
                    "url": link(e.repo, e.file, e.line) if link and e.file and not e.file.startswith("__") else None})
    return out[:20]


def _item(f: Finding, link: Optional[LinkFn]) -> dict:
    return {
        "fingerprint": f.fingerprint,
        "rule": f.rule,
        "title": f.title.replace("`", ""),
        "severity": f.severity,
        "category": CATEGORY.get(f.category, f.category.replace("-", " ").capitalize()),
        "source": SOURCE.get(f.source, f.source),
        "location": {"repo": f.repo, "layer": LAYER.get(f.repo, f.repo), "file": f.file, "line": f.line,
                     "url": link(f.repo, f.file, f.line) if link and f.file else None},
        "problem": f.message,
        "impact": f.impact,
        "affected": _affected(f, link),
        "resolution": f.resolution,
    }


def build_document(result: ReviewResult, link: Optional[LinkFn] = None) -> dict:
    cs, report = result.changeset, result.report or {}
    graph = [f for f in result.findings if f.source == "graph"]
    ai = [f for f in result.findings if f.source == "llm" and not _duplicate_of_graph(f, graph)]
    ordered = sorted(graph + ai, key=lambda f: (severity_rank(f.severity), f.source != "graph", f.file, f.line))

    blocking_categories = BLOCKING_CATEGORIES
    issues, regressions, awaiting = [], [], []
    for f in ordered:
        if f.pending:  # points at another layer's change that is not raised yet: tracked, not counted against this PR
            awaiting.append(_item(f, link))
        elif f.source == "graph" and f.category in blocking_categories and f.severity in ("critical", "high"):
            # Only deterministic findings can block. An AI finding is advice, however severe it sounds: a single
            # non-repeatable model run must never turn a PR red (see "AI-suggested" in the comment).
            issues.append(_item(f, link))
        elif f.severity != "info":
            regressions.append(_item(f, link))
    for i, it in enumerate(issues + regressions + awaiting, 1):
        it["number"] = i

    counts = defaultdict(int)
    for it in issues:
        counts[it["severity"]] += 1
    if issues:
        verdict = VERDICT_CHANGES
        n = len(issues)
        reason = (f"{n} {'issue' if n == 1 else 'issues'} must be resolved before merging ("
                  + ", ".join(f"{counts[s]} {s}" for s in ("critical", "high") if counts[s]) + ").")
    elif regressions and not (awaiting and all(r["source"] == SOURCE["llm"] for r in regressions)):
        # AI advice alone must not hide a missing companion pull request: it stays "waiting" (see below)
        verdict = VERDICT_REVIEW
        reason = (f"No blocking issues; {len(regressions)} regression {'risk' if len(regressions) == 1 else 'risks'} "
                  f"should be verified.")
    elif awaiting:
        layers = sorted({a for it in awaiting for a in [_TARGET_NAME.get(it["rule"], "another layer")]})
        verdict = VERDICT_WAITING
        reason = (f"{len(awaiting)} {'reference points' if len(awaiting) == 1 else 'references point'} at {' / '.join(layers)} changes that are not in develop or in a related "
                  f"pull request yet. Nothing else needs fixing; re-run once the companion pull request is raised.")
    else:
        verdict, reason = VERDICT_OK, "No security issues, blockers or regression risks were found in the changed code."

    outside = result.impact.outside({cs.role: cs.paths})
    by_layer: dict[str, dict] = {}
    for i in sorted(outside, key=lambda i: (i.depth, -i.confidence)):
        layer = by_layer.setdefault(i.node.repo, {"layer": LAYER.get(i.node.repo, i.node.repo), "files": set(),
                                                  "direct": set(), "examples": []})
        layer["files"].add(i.node.file)
        if i.depth <= 1:
            layer["direct"].add(i.node.file)
        if len(layer["examples"]) < 6 and i.node.name not in layer["examples"] and not _UNKNOWN_URL.match(i.node.name):
            layer["examples"].append(i.node.name)
    impact = [{"layer": v["layer"], "files": len(v["files"]), "direct": len(v["direct"]), "examples": v["examples"]}
              for k, v in sorted(by_layer.items())]

    summary = report.get("overview") or _fallback_summary(result)
    baseline = [{"layer": LAYER.get(k, k), "ref": v.get("ref", ""), "commit": (v.get("commit") or "")[:8],
                 "synced": v.get("indexed_at", "")} for k, v in (result.baseline or {}).items() if v and v.get("commit")]
    notes = [n for n in result.notes if not n.startswith("LLM skipped")]
    if not result.llm.get("called"):
        notes.append("AI review was not run for this review; results come from the knowledge graph only.")

    return {
        "verdict": verdict,
        "verdict_reason": reason,
        "risk": {"score": result.risk.score, "level": result.risk.level,
                 "factors": [{"name": f.name, "points": round(f.points), "detail": f.detail} for f in result.risk.factors]},
        "scope": {"repo": cs.role, "layer": LAYER.get(cs.role, cs.role),
                  "source_branch": cs.source_branch.removeprefix("origin/").removeprefix("refs/heads/"),
                  "target_branch": (cs.target_branch or "develop").removeprefix("origin/"),
                  "files": [{"path": f.path, "status": f.status, "lines": f.lines_changed} for f in cs.files],
                  "lines": cs.lines_changed, "url": cs.url},
        "summary": summary,
        "issues": issues,
        "regressions": regressions,
        "awaiting": awaiting,
        "related": getattr(result, "related", []),
        "dependencies": getattr(result, "dependencies", []),
        "observations": [{"title": o["title"], "problem": o.get("problem", ""), "file": o.get("file", ""),
                          "line": o.get("line", 0)} for o in report.get("other_observations", [])],
        "impact": impact,
        "baseline": baseline,
        "notes": notes,
    }


_TARGET_NAME = {"unresolved-http": "Web API", "unresolved-api_field": "Web API", "unresolved-sql_table": "database",
                "unresolved-sql_column": "database", "unresolved-sql_proc": "database", "unresolved-ef_table": "database",
                "unresolved-ef_column": "database"}


def _fallback_summary(result: ReviewResult) -> str:
    cs = result.changeset
    changed = [c for c in result.changes.values() if c.change != "added" or c.renamed_from]
    names = ", ".join(sorted({c.node.name for c in changed})[:6])
    text = (f"This change modifies {_n(len(cs.files), 'file')} ({_n(cs.lines_changed, 'line')}) in the "
            f"{LAYER.get(cs.role, cs.role)}.")
    if names:
        text += f" Changed definitions include {names}."
    outside = result.impact.outside({cs.role: cs.paths})
    files = {(i.node.repo, i.node.file) for i in outside}
    direct = {(i.node.repo, i.node.file) for i in outside if i.depth <= 1}
    indirect = len(files) - len(direct)
    if not files:
        text += " Nothing outside the change depends on the modified definitions."
    elif direct and indirect:
        text += (f" Outside the change, {_n(len(direct), 'file')} {'uses' if len(direct) == 1 else 'use'} it directly "
                 f"and {indirect} more depend on it indirectly, through other code.")
    elif direct:
        text += f" Outside the change, {_n(len(direct), 'file')} {'uses' if len(direct) == 1 else 'use'} it directly."
    else:
        text += f" Outside the change, {_n(indirect, 'file')} depend on it indirectly, through other code."
    return text


def fingerprints(doc: dict) -> set[str]:
    """Every issue this review reports (to resolve, to verify, or waiting on companion changes). Inline threads whose
    fingerprint is not in here are closed as fixed."""
    return {i["fingerprint"] for key in ("issues", "regressions", "awaiting") for i in doc.get(key, [])
            if isinstance(i, dict) and i.get("fingerprint")}


# Deterministic findings that are reported but never fail the gate: a credential that was already on the target branch
# before this pull request is not something this pull request can be blocked for.
NON_GATING_RULES = frozenset({"existing-secret", "companion-unmet"})


def gate(doc: dict, fail_on: str) -> bool:
    """True when the review should fail the PR status / CI gate: any deterministic (knowledge-graph) finding at or above
    `fail_on`, whether it is listed to fix (`issues`) or to verify (`regressions`). AI findings are advice and never
    fail a build; findings waiting on companion pull requests (`awaiting`) never count against this one."""
    fail_on = (fail_on or "high").strip().lower()
    if fail_on == "none":
        return False
    limit = severity_rank(fail_on)
    return any(severity_rank(i["severity"]) <= limit
               for key in ("issues", "regressions") for i in doc.get(key, [])
               if i.get("source") != SOURCE["llm"] and not i.get("pending") and i.get("rule") not in NON_GATING_RULES)


def pr_status(doc: dict, fail_on: str) -> tuple[str, str]:
    """(state, description) for the pull request status: failed / pending (waiting on companion PRs) / succeeded."""
    desc = f"{doc['verdict']}: risk {doc['risk']['level']} ({doc['risk']['score']}/100)"
    if gate(doc, fail_on):
        return "failed", desc
    # Waiting on a companion PR keeps the status pending whatever else is reported (a required status then blocks the
    # merge until the companion PR is raised), so neither AI advice nor a to-verify item can turn it green.
    return ("pending" if doc.get("awaiting") or doc["verdict"] == VERDICT_WAITING else "succeeded"), desc
