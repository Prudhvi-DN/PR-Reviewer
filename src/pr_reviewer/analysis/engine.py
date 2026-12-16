"""Review pipeline: baseline graph → PR overlay → diff → impact → rules → risk → LLM."""
from __future__ import annotations

import time
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Callable, Optional

from ..builder import Progress, _noop, build_graph, overlay_facts, overlay_many, repo_for
from ..config import Settings, severity_rank
from ..gitio import GitRepo
from ..graph.model import CONTAINS
from ..graph.store import FactStore
from .changeset import ChangeSet
from .diff import NodeChange, graph_diff
from .impact import REPORTABLE, Impact, compute_impact
from .llm_review import run_llm_review
from .risk import Risk, score_risk
from .secrets import ALLOW_FILE, find_committed_secrets, redact
from .sqlproj import sqlproj_gaps
from .rules import _NEW_UNRESOLVED, Finding, RuleContext, cap, evidence_of, label, run_rules


@dataclass
class ReviewResult:
    changeset: ChangeSet
    findings: list[Finding]
    risk: Risk
    impact: Impact
    changes: dict[str, NodeChange]
    summary: str = ""
    notes: list[str] = field(default_factory=list)
    baseline: dict = field(default_factory=dict)
    llm: dict = field(default_factory=dict)        # stats: prompt chars/tokens, called, model
    llm_prompt: str = ""
    graph_stats: dict = field(default_factory=dict)
    report: dict = field(default_factory=dict)     # AI review report (overview, verdict, security, blockers, …)
    related: list[dict] = field(default_factory=list)       # related PRs applied to the baseline
    dependencies: list[dict] = field(default_factory=list)  # what this PR needs from those PRs (merge order)

    def to_dict(self, detailed: bool = False) -> dict:
        cs = self.changeset
        outside = self.impact.outside({cs.role: cs.paths})
        out = {
            "pr": {"url": cs.url, "title": cs.title, "repo": cs.role, "files": len(cs.files),
                   "lines_changed": cs.lines_changed, "source_branch": cs.source_branch,
                   "target_branch": cs.target_branch, "head_sha": cs.head_sha},
            "risk": self.risk.to_dict(),
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "impact": [{"repo": i.node.repo, "file": i.node.file, "line": i.node.line, "kind": i.node.kind,
                        "name": i.node.name, "depth": i.depth, "confidence": i.confidence} for i in outside],
            "notes": self.notes,
            "baseline": self.baseline,
            "llm": self.llm,
            "report": self.report,
            "related": self.related,
            "dependencies": self.dependencies,
        }
        if detailed:
            out["files"] = [{"path": f.path, "status": f.status, "old_path": f.old_path, "patch": redact(f.patch)[:200_000],
                             "lines_changed": f.lines_changed}
                            for f in cs.files]
            out["changes"] = [{"id": c.id, "change": c.change, "kind": c.node.kind, "name": c.node.name,
                               "repo": c.node.repo, "file": c.node.file, "line": c.node.line, "details": c.details,
                               "renamed_to": c.renamed_to}
                              for c in self.changes.values() if c.node.kind in REPORTABLE][:500]
            out["graph"] = self.impact_graph()
            out["llm_prompt"] = self.llm_prompt
            out["graph_stats"] = self.graph_stats
        return out

    def impact_graph(self, limit: int = 220) -> dict:
        """Nodes/edges for visualising the blast radius: changed nodes → … → impacted nodes."""
        flagged: dict[tuple, str] = {}
        for f in self.findings:
            for e in f.evidence:
                key = (e.repo, e.file, e.line)
                if f.severity in ("critical", "high") or key not in flagged:
                    flagged[key] = f.severity
        nodes: dict[str, dict] = {}
        edges: set[tuple[str, str]] = set()
        lookup = {i.node.id: i.node for i in self.impact.items.values()}
        lookup.update({c.id: c.node for c in self.changes.values()})

        def add(nid: str, **extra) -> None:
            n = lookup.get(nid)
            if n is None:
                return
            if nid not in nodes:
                nodes[nid] = {"id": nid, "label": n.name, "kind": n.kind, "repo": n.repo, "file": n.file,
                              "line": n.line, "severity": flagged.get((n.repo, n.file, n.line))}
            nodes[nid].update({k: v for k, v in extra.items() if v is not None})

        for seed in self.impact.seeds:
            add(seed, change=self.changes[seed].change if seed in self.changes else "touched", depth=0)
        for item in sorted(self.impact.items.values(), key=lambda i: (-i.confidence, i.depth))[:limit]:
            for a, b in zip(item.path, item.path[1:]):
                if a in lookup and b in lookup:
                    add(a)
                    add(b)
                    edges.add((a, b))
            add(item.node.id, depth=item.depth, confidence=item.confidence)
        return {"nodes": list(nodes.values()), "edges": [{"source": a, "target": b} for a, b in sorted(edges)]}


# Which layer must provide the target of an unresolved cross-layer reference.
_TARGET_LAYER = {"http": "webapi", "api_field": "webapi", "sql_table": "database", "sql_column": "database",
                 "sql_proc": "database", "ef_table": "database", "ef_column": "database"}
_LAYER_NAME = {"webapi": "Web API", "database": "database", "webapp": "Angular app"}


def mark_pending(findings: list[Finding], cs: ChangeSet, related_roles: set[str]) -> None:
    """A reference into another layer that exists nowhere yet may simply be waiting for that layer's PR."""
    for f in findings:
        if not f.rule.startswith("unresolved-"):
            continue
        target = _TARGET_LAYER.get(f.rule[len("unresolved-"):])
        if target is None or target == cs.role or target in related_roles:
            continue  # same layer (a real miss), or a related PR for that layer exists and still lacks it
        f.pending = True
        f.confidence = min(f.confidence, 0.6)
        f.message += (f" It is not in develop or in any related pull request, so it may be waiting for the "
                      f"{_LAYER_NAME.get(target, target)} change that has not been raised yet.")


def merge_dependencies(base, base_rel, g1, cs: ChangeSet, related: list) -> list[dict]:
    """What this PR uses that only exists in a related PR (so that PR has to be merged first)."""
    out = []
    for rp in related:
        provided = [n for n in base_rel.graph.nodes.values()
                    if n.repo == rp.role and n.file in rp.changeset.paths and n.id not in base.graph.nodes]
        names: dict[str, None] = {}
        for n in provided:
            for e in g1.in_edges(n.id):
                src = g1.nodes.get(e.src)
                if e.kind != CONTAINS and src is not None and src.repo == cs.role and src.file in cs.paths:
                    names[n.name] = None
                    break
        if names:
            out.append({**rp.summary(), "provides": list(names)[:8], "count": len(names)})
    return out


def _dynamic_url(url: str) -> bool:
    """A URL whose path the indexer could not read (built from runtime values): nothing to compare with."""
    segs = [s for s in (url or "").split("/") if s]
    return not segs or all(s == "{}" for s in segs) or any(s.endswith("*") for s in segs)


def unmet_companion_needs(base, g1, cs: ChangeSet, related: list) -> list[Finding]:
    """The reverse of 'waiting on companion changes': references a related PR adds into THIS PR's layer that still
    point at nothing with this PR applied. The related PR needs something that neither develop nor this PR provides,
    or it calls it by a name this PR does not use. Which side is wrong can't be told, so these are listed to verify
    and never fail this PR (the related PR's own review reports them as defects once it is re-run)."""
    out: list[Finding] = []
    for rp in related:
        if rp.role == cs.role:
            continue
        paths = rp.changeset.paths
        groups: dict[tuple[str, str], list] = {}
        for key, res in g1.resolutions.items():
            if res.dst is not None or _TARGET_LAYER.get(key[1]) != cs.role or key[1] not in _NEW_UNRESOLVED:
                continue
            src = g1.nodes.get(key[0])
            if src is None or src.repo != rp.role or src.file not in paths:
                continue
            if key in base.graph.resolutions:
                continue  # already on develop (resolved or not): not something this feature adds
            if key[1] == "http" and _dynamic_url(res.ref.data.get("url", "")):
                continue
            groups.setdefault((key[1], key[2] or res.ref.target), []).append((src, res))
        for (kind, target), hits in sorted(groups.items()):
            severity, text = _NEW_UNRESOLVED[kind]
            src = hits[0][0]
            layer = _LAYER_NAME.get(rp.role, rp.role)
            out.append(Finding(
                rule="companion-unmet", severity=severity, category="companion",
                title=(f"The related {layer} PR" + (f" {rp.label}" if rp.label.startswith("#") else "")
                       + f" needs `{target}`, which this PR does not provide"),
                message=(f"{cap(label(src))} in related pull request {rp.label}" + (f" ({rp.url})" if rp.url else "") + f" {text} (`{target}`), and it "
                         f"is still missing with this pull request applied. Either this pull request should provide it, or "
                         f"the related pull request refers to it by the wrong name."),
                repo=src.repo, file=src.file, line=hits[0][1].ref.data.get("line") or src.line,
                evidence=[evidence_of(s, f"in related PR {rp.label}") for s, _ in hits[:10]],
                impact=f"The {layer} change of this feature will fail at runtime once both pull requests are merged.",
                resolution=(f"Add `{target}` to this pull request with the name and shape the related pull request uses, "
                            f"or change the related pull request to use what this pull request provides."),
                confidence=0.8))
    return out


class AiNotConfigured(RuntimeError):
    """The AI review is mandatory and OPENAI_API_KEY / PRR_OPENAI_MODEL are not set."""


def review(settings: Settings, cs: ChangeSet, use_llm: bool = True, log: Callable[[str], None] = lambda _: None,
           progress: Progress = _noop, related: Optional[list] = None) -> ReviewResult:
    """`use_llm=False` exists for the test suite only: every real review (CLI, pipeline, web UI) includes the AI review."""
    if use_llm and settings.ai_missing():
        raise AiNotConfigured(settings.ai_missing())
    related = related or []
    def step(name: str, fn, detail_fn=lambda r: {}):
        progress(name, "running", {})
        t0 = time.time()
        try:
            res = fn()
        except Exception as exc:
            progress(name, "failed", {"error": redact(str(exc))})
            raise
        progress(name, "done", {**detail_fn(res), "ms": int((time.time() - t0) * 1000)})
        return res

    # Facts and the baseline refs are read in one transaction, so they come from the same index run.
    roles = ("webapp", "webapi", "database")
    store = FactStore(settings.graph_path)
    try:
        fact_list, meta = store.snapshot([f"base:{r}" for r in roles] + ["missing"])
    finally:
        store.close()
    facts = {(f.repo, f.path): f for f in fact_list}
    if not facts:
        raise RuntimeError(f"No baseline graph at {settings.graph_path}. Run `prr index` first.")
    baseline = {r: meta.get(f"base:{r}") or {} for r in roles}

    notes: list[str] = []
    repo = repo_for(settings, cs.role)
    repo = repo if repo and repo.is_repo() else None

    log("building baseline graph")
    base = step("graph", lambda: build_graph(facts, sql_layout=settings.sql_layout),
                lambda b: {"nodes": len(b.graph.nodes), "files": len(facts)})
    base_rel = base
    if related:
        by_role: dict[str, list] = defaultdict(list)
        for rp in related:
            by_role[rp.role].extend(rp.changeset.files)
        log(f"applying {len(related)} related pull request(s) to develop")
        base_rel = overlay_many(base, by_role)
    log("applying PR changes")
    head = step("overlay", lambda: overlay_facts(base_rel, cs.role, cs.files),
                lambda h: {"files": len(cs.files), "nodes": len(h.graph.nodes), "related": len(related)})
    g0, g1 = base_rel.graph, head.graph

    changes = step("diff", lambda: graph_diff(g0, g1), lambda c: _count_changes(c))
    impact = step("impact", lambda: compute_impact(g0, g1, changes, max_depth=settings.impact_max_depth),
                  lambda i: _impact_detail(i, cs))
    allow = _secrets_allowlist(cs, repo, (baseline.get(cs.role) or {}).get("ref") or "")
    if cs.file(ALLOW_FILE) is not None:
        notes.append(f"This pull request changes `{ALLOW_FILE}` (the committed-secret allowlist). Its new entries are "
                     f"not applied to this review: secrets are checked against the allowlist of the target branch, so a "
                     f"pull request cannot silence its own findings. Check that the change only allows values that are "
                     f"not credentials; it takes effect once merged.")
    findings = step("rules", lambda: run_rules(RuleContext(g0, g1, changes, impact, cs)) + find_committed_secrets(cs, allow)
                    + sqlproj_gaps(settings, cs, baseline), lambda f: _severity_counts(f))
    target = (cs.target_branch or settings.base_branch).removeprefix("origin/")
    if cs.meta.get("merged_with_target"):
        notes.append(f"This pull request's branch is behind {target}; it was reviewed as merged into the "
                     f"current {target}, so other people's later changes are not blamed on it.")
    if cs.meta.get("merge_conflicts"):
        files = cs.meta.get("conflicted_files") or []
        notes.append(f"This pull request has merge conflicts with {target}"
                     + (f" in {', '.join(f'`{f}`' for f in files[:5])}" if files else "")
                     + f". Definitions {target} added to those files since the branch was created are kept in the review "
                     f"(they are not reported as removed), but resolve the conflicts and re-run the review before merging.")
    missing = {r: why for r, why in (meta.get("missing") or {}).items() if r != cs.role}
    if missing:
        # Those layers have no baseline for this target branch: references into them can't be checked either way.
        findings = [f for f in findings if not (f.rule.startswith("unresolved-")
                                                and _TARGET_LAYER.get(f.rule[len("unresolved-"):]) in missing)]
        for r, why in sorted(missing.items()):
            notes.append(f"Not checked against the {_LAYER_NAME.get(r, r)}: {why}, so references from this change into "
                         f"the {_LAYER_NAME.get(r, r)} were not verified.")
    mark_pending(findings, cs, {rp.role for rp in related})
    if not related and any(f.pending for f in findings):
        notes.append("No related pull requests were found for this feature. If it also has pull requests in another "
                     "repository, link them to the same work item (or add them as related pull requests) and review again.")
    dependencies = merge_dependencies(base, base_rel, g1, cs, related) if related else []
    if related:
        findings += unmet_companion_needs(base, g1, cs, related)
    if cs.role not in {r for r, _ in facts}:
        notes.append(f"The baseline graph has no `{cs.role}` files; check PRR_{cs.role.upper()}_PATH and re-run `prr index`.")

    summary, llm_stats, prompt, report = "", {}, "", {}
    if use_llm:
        log("running LLM review")
        llm = step("llm", lambda: run_llm_review(settings, cs, [f for f in findings if not f.pending], impact,
                                                 _reader(settings, baseline), changes, [rp.summary() for rp in related]),
                   lambda r: {**r.stats, "error": r.error, "model": settings.openai_model,
                              "verdict": r.report.get("verdict"),
                              **{k: len(r.report.get(k, [])) for k in ("security", "blockers", "regression_risks")}})
        summary, prompt, report = llm.summary, llm.prompt, llm.report
        llm_stats = {**llm.stats, "model": settings.openai_model, "error": llm.error}
        findings += llm.findings
        if llm.error:
            notes.append(llm.error)
        findings.sort(key=lambda f: (severity_rank(f.severity), f.source != "graph", f.repo, f.file, f.line))
    else:
        progress("llm", "skipped", {"reason": "AI review not run (internal test mode)"})

    # Defect history comes from the baseline (develop), not whatever branch the local checkout happens to be on.
    history_ref = (baseline.get(cs.role) or {}).get("ref") or "HEAD"
    risk = step("risk", lambda: score_risk(cs, [f for f in findings if not f.pending], impact, changes, g1, repo,
                                           settings.history_days, history_ref),
                lambda r: {"score": r.score, "level": r.level})
    return ReviewResult(cs, findings, risk, impact, changes, summary, notes, baseline, llm_stats, prompt,
                        {"baseline_nodes": len(g0.nodes), "baseline_files": len(facts)}, report,
                        [rp.summary() for rp in related], dependencies)


def _secrets_allowlist(cs: ChangeSet, repo: Optional[GitRepo], ref: str) -> str:
    """`.prr-secrets-allow` of the target branch, never the PR's own version: a PR that adds or edits the allowlist
    must not silence its own findings. Read from the baseline checkout at the base ref; when that is not available,
    from the base side of the PR's change to the file (empty when the PR adds it)."""
    own = cs.file(ALLOW_FILE)
    if repo is not None:
        try:
            text = repo.read_file(ref or "HEAD", ALLOW_FILE)
            if text is not None:
                return text
            if own is None:
                return ""
        except Exception:
            pass
    if own is not None:
        return (own.base_content or "") if own.status != "added" else ""
    return ""


def _count_changes(changes: dict[str, NodeChange]) -> dict:
    out = {"added": 0, "removed": 0, "modified": 0}
    for c in changes.values():
        if c.node.kind in REPORTABLE:
            out[c.change] += 1
    return out


def _impact_detail(impact: Impact, cs: ChangeSet) -> dict:
    outside = impact.outside({cs.role: cs.paths})
    return {"nodes": len(outside), "files": len({(i.node.repo, i.node.file) for i in outside}),
            "repos": sorted({i.node.repo for i in outside})}


def _severity_counts(findings: list[Finding]) -> dict:
    out: dict[str, int] = {}
    for f in findings:
        out[f.severity] = out.get(f.severity, 0) + 1
    return {"findings": len(findings), **out}


def _reader(settings: Settings, baseline: dict) -> Callable[[str, str], Optional[str]]:
    """Read baseline file content from the configured repos (for LLM context snippets)."""

    @lru_cache(maxsize=256)
    def read(repo: str, path: str) -> Optional[str]:
        p = settings.repo_path(repo)
        if not p or not path or path.startswith("__"):
            return None
        ref = (baseline.get(repo) or {}).get("ref") or "HEAD"
        return GitRepo(p).read_file(ref, path)

    return read
