"""LLM review report (OpenAI): a written review of the code changes, grounded in the knowledge graph.

Each review is independent of the pull request itself: the model sees only the code
changes and what the knowledge graph says about them, never the PR title or
description, so its judgement can't be steered by how the change is described.

What the model receives (and nothing else from the codebase):
  1. the diff of the changed files,
  2. the knowledge-graph context: every changed symbol, what depends on it in each
     layer (Angular / API / database) and the dependency chains between them,
  3. the deterministic findings from the graph rules,
  4. short excerpts of the most relevant affected code outside the change.

It returns a written report — overview, verdict, security issues, blockers and
regression risks — in plain language for developers, not code and not step-by-step
instructions. Items that point at a changed file are also kept as findings so they
can be shown inline and counted in the risk score.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from ..config import Settings
from .changeset import ChangeSet
from .diff import NodeChange
from .impact import REPORTABLE, Impact, Impacted
from .rules import Evidence, Finding
from .secrets import redact

LAYER = {"webapp": "Angular web app", "webapi": ".NET Web API", "database": "SQL Server database", "devdb": "dev database"}
VERDICTS = ("blocked", "needs attention", "looks safe")
_SEV = ("critical", "high", "medium", "low")

SYSTEM_PROMPT = """You are a senior engineer reviewing the changes of one feature branch. The system has three
parts: an Angular web app, an ASP.NET Core Web API and a SQL Server database. You are not told the purpose of
the change; infer it from the code.

If team conventions are listed, they are this codebase's own rules: report a changed line that breaks one (in the
section its harm belongs to, else in other_observations), and never suggest something a convention rules out.

If related pull requests of the same feature are listed, their changes are part of the system as far as this
review is concerned: treat what they add as existing, and never report it as missing.

Scope: review ONLY what the changed lines of this branch introduce. Never report problems in code the branch did
not change, even if you notice them in the context excerpts; unchanged code may only appear as an affected area.

You also get a knowledge graph of the whole system, built from the latest develop branch. It tells you which code
in every layer depends on what was changed, through which chain, and which breakages static analysis already
found. Use it to judge regressions: what else could stop working or behave differently because of this change.

What to look for:
- Security: injection (SQL, command), missing or weakened authorization or authentication, exposure of sensitive
  data or credentials, unsafe deserialization, insecure direct object references, missing input validation at
  trust boundaries, logging of personal data.
- Blockers: defects that break functionality, corrupt or lose data, fail at deploy or migration time, or make the
  change unsafe to merge.
- Regression risks: behaviour that changes for existing callers, based on the knowledge-graph context. Name the
  affected areas (layer and component, endpoint, table).

How to write each item:
- Plain, professional language. No code, no code blocks, no diffs, no pseudo-code, no emojis.
- Use exact names: file paths, classes, methods, properties, endpoints (HTTP method and route), tables, columns.
- "problem": what is wrong in the changed code and where.
- "impact": who or what is affected and how (users, data, other screens or services).
- "resolution": the end state that must be true once the issue is resolved, described precisely enough that
  another engineer or an AI coding assistant can implement it without further context. Describe the outcome,
  not code.
- Each issue appears in exactly one section. Fewer, well-founded items beat speculative ones. Empty lists are fine.
- "file" is the changed file's path exactly as written after "b/" in the diff header, "line" a line on the new
  side of that diff; use "" and 0 when the item is not about one changed line.
- Secret values in the diff are masked as «redacted-secret»; the key names show what was committed.
- Production data differs from dev data; never assume what the data contains.
- Do not speculate about business meaning beyond what the names in the code state.

Respond with JSON only, in this shape:
{"overview": "<3-5 sentences: what the change does, judged from the code, and its overall quality>",
 "verdict": "blocked | needs attention | looks safe",
 "verdict_reason": "<one sentence>",
 "security": [{"title": "<short>", "severity": "critical|high|medium|low", "file": "", "line": 0,
               "symbol": "<main class/method/endpoint/table>", "problem": "", "impact": "", "resolution": ""}],
 "blockers": [<same fields>],
 "regression_risks": [<same fields plus "affected": ["<Angular app | Web API | Database>: <component, endpoint or table>"]>],
 "other_observations": [<same fields>]}"""


@dataclass
class LlmResult:
    summary: str
    findings: list[Finding]
    error: Optional[str] = None
    prompt: str = ""                 # exactly what is (or would be) sent to the model
    usage: dict = field(default_factory=dict)
    called: bool = False
    report: dict = field(default_factory=dict)

    @property
    def stats(self) -> dict:
        return {"called": self.called, "prompt_chars": len(self.prompt) + len(SYSTEM_PROMPT),
                "est_prompt_tokens": (len(self.prompt) + len(SYSTEM_PROMPT)) // 4, **self.usage}


# ── prompt ───────────────────────────────────────────────────────────────────

def _snippet(read: Callable[[str, str], Optional[str]], repo: str, path: str, start: int, end: int, pad: int = 2) -> str:
    src = read(repo, path)
    if not src:
        return ""
    lines = src.splitlines()
    a, b = max(1, start - pad), min(len(lines), max(end, start) + pad, start + 40)
    return "\n".join(f"{i:>5} {lines[i - 1]}" for i in range(a, b + 1))


def _where(n) -> str:
    return f"{n.file}:{n.line}" if n.file and not n.file.startswith("__") else LAYER.get(n.repo, n.repo)


def graph_context(cs: ChangeSet, changes: dict[str, NodeChange], impact: Impact, budget: int) -> str:
    """Readable summary of what the change touches and what depends on it, layer by layer."""
    by_seed: dict[str, list[Impacted]] = defaultdict(list)
    for item in impact.items.values():
        by_seed[item.seed].append(item)
    lookup = {i.node.id: i.node for i in impact.items.values()}
    lookup.update({c.id: c.node for c in changes.values()})

    out: list[str] = []
    changed = [c for c in changes.values() if c.node.kind in REPORTABLE and (c.change != "added" or c.renamed_from)]
    added = [c for c in changes.values() if c.node.kind in REPORTABLE and c.change == "added" and not c.renamed_from]
    if not changed and not added:
        return "The graph found no changed symbols (only comments, formatting or files it does not model).\n"

    for c in sorted(changed, key=lambda c: -len(by_seed.get(c.id, [])))[:20]:
        n = c.node
        what = f"renamed to `{lookup[c.renamed_to].name}`" if c.renamed_to and c.renamed_to in lookup else c.change
        out.append(f"\n### {LAYER.get(n.repo, n.repo)} — {n.kind} `{n.name}` ({_where(n)}): {what}\n")
        if c.details:
            out.append("Details: " + "; ".join(c.details[:6]) + "\n")
        deps = sorted(by_seed.get(c.id, []), key=lambda i: (i.depth, -i.confidence))
        outside = [i for i in deps if not (i.node.repo == cs.role and i.node.file in cs.paths)]
        if not outside:
            out.append("Nothing outside the change depends on it.\n")
            continue
        layers: dict[str, list[Impacted]] = defaultdict(list)
        for i in outside:
            layers[i.node.repo].append(i)
        for repo, items in layers.items():
            names = ", ".join(f"{i.node.kind} `{i.node.name}` ({_where(i.node)}, depth {i.depth})" for i in items[:10])
            more = f" and {len(items) - 10} more" if len(items) > 10 else ""
            out.append(f"Depends on it in the {LAYER.get(repo, repo)}: {names}{more}.\n")
        chains = sorted({" → ".join(lookup[x].name for x in i.path if x in lookup) for i in outside
                         if len({lookup[x].repo for x in i.path if x in lookup}) > 1 or i.depth >= 3})
        if chains:
            out.append("Dependency chains (changed → dependent): " + "; ".join(chains[:5]) + ".\n")
        if sum(len(p) for p in out) > budget:
            out.append("\n(further changed symbols omitted for length)\n")
            break
    if added:
        names = ", ".join(f"{c.node.kind} `{c.node.name}`" for c in added[:15])
        out.append(f"\n### New symbols (no existing dependents)\n{names}{' and more' if len(added) > 15 else ''}.\n")
    return "".join(out)


RULES_FILE_IN_REPO = ".prr/review-rules.md"
_RULES_MAX = 6000


def _default_rules_dir() -> Optional[Path]:
    d = Path(__file__).resolve().parents[3] / "review-rules"     # <project>/review-rules (also /app/review-rules)
    return d if d.is_dir() else None


def team_rules(settings: Settings, role: str, read: Optional[Callable[[str, str], Optional[str]]] = None) -> str:
    """House rules the AI review applies: `common.md` + `<role>.md` from PRR_REVIEW_RULES (default: the
    review-rules folder of this project), then the repo's own `.prr/review-rules.md` from the latest baseline. Read
    from the baseline, never from the pull request, so a PR can't rewrite the rules it is checked against."""
    parts = []
    folder = Path(settings.review_rules) if settings.review_rules else _default_rules_dir()
    if folder and folder.is_dir():
        for name in ("common.md", f"{role}.md"):
            f = folder / name
            if f.is_file():
                parts.append(f.read_text(encoding="utf-8").strip())
    if read is not None:
        try:
            own = read(role, RULES_FILE_IN_REPO)
        except Exception:  # noqa: BLE001 - optional file
            own = None
        if own and own.strip():
            parts.append(own.strip())
    return "\n\n".join(p for p in parts if p)[:_RULES_MAX]


def build_prompt(cs: ChangeSet, findings: list[Finding], impact: Impact,
                 read: Callable[[str, str], Optional[str]], budget: int,
                 changes: Optional[dict[str, NodeChange]] = None, related: Optional[list[dict]] = None, rules: str = "") -> str:
    # Deliberately no PR title / description: the review is about the code only.
    parts = [f"Repository changed: {LAYER.get(cs.role, cs.role)} ({cs.role}); "
             f"{len(cs.files)} file(s), {cs.lines_changed} line(s).\n"]
    if related:
        parts.append("\n## Related pull requests of the same feature (treated as existing code)\n")
        for r in related:
            parts.append(f"- {LAYER.get(r['role'], r['role'])} PR #{r['number']} \"{r['title']}\" "
                         f"({r['files']} file(s), found via {r['via']})\n")
    if rules:
        parts.append("\n## Team conventions for this codebase (apply them to the changed lines)\n")
        parts.append(redact(rules) + "\n")
    parts.append("\n## Code changes\n")
    used = sum(len(p) for p in parts)
    diff_budget = int(budget * 0.5)
    ordered = sorted(cs.files, key=lambda f: -f.lines_changed)
    for idx, f in enumerate(ordered):
        patch = redact(f.patch) or f"(no textual diff: {f.status})\n"
        if used + len(patch) > diff_budget:
            patch = patch[: max(0, diff_budget - used)] + "\n... (diff truncated)\n"
        parts.append(f"```diff\n{patch}```\n")
        used += len(patch)
        if used >= diff_budget:
            rest = [x.path for x in ordered[idx + 1:]]
            if rest:
                parts.append(f"(diffs not shown for: {', '.join(rest[:20])})\n")
            break

    parts.append("\n## Knowledge graph: what the change touches and what depends on it\n")
    ctx = graph_context(cs, changes or {}, impact, int(budget * 0.2))
    parts.append(ctx)
    used += len(ctx)

    parts.append("\n## Breakages already found by static analysis of the graph\n")
    if findings:
        for f in findings[:25]:
            ev = "; ".join(f"{e.repo}: {e.name}" for e in f.evidence[:6] if e.name)
            parts.append(f"- [{f.severity}] {f.title}" + (f" — affected: {ev}" if ev else "") + "\n")
    else:
        parts.append("- none\n")

    parts.append("\n## Excerpts of affected code outside the change (from latest develop)\n")
    flagged = {(e.repo, e.file, e.line) for f in findings for e in f.evidence}
    candidates = sorted(impact.outside({cs.role: cs.paths}),
                        key=lambda i: ((i.node.repo, i.node.file, i.node.line) not in flagged,
                                       i.node.repo == cs.role, i.depth, -i.confidence))
    shown = 0
    for item in candidates:
        n = item.node
        snip = redact(_snippet(read, n.repo, n.file, n.line, n.end_line or n.line))
        if not snip:
            continue
        block = f"### {LAYER.get(n.repo, n.repo)} — {n.kind} `{n.name}` ({n.file}:{n.line}), depth {item.depth}\n```\n{snip}\n```\n"
        if used + len(block) > budget:
            break
        parts.append(block)
        used += len(block)
        shown += 1
        if shown >= 20:
            break
    if not shown:
        parts.append("(none)\n")
    return "".join(parts)


# ── call + parse ─────────────────────────────────────────────────────────────

def run_llm_review(settings: Settings, cs: ChangeSet, findings: list[Finding], impact: Impact,
                   read: Callable[[str, str], Optional[str]],
                   changes: Optional[dict[str, NodeChange]] = None, related: Optional[list[dict]] = None) -> LlmResult:
    prompt = build_prompt(cs, findings, impact, read, settings.llm_max_context_chars, changes, related,
                          rules=team_rules(settings, cs.role, read))
    if not settings.openai_api_key or not settings.openai_model:
        return LlmResult("", [], "LLM skipped: set OPENAI_API_KEY and PRR_OPENAI_MODEL to enable it", prompt)
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url or None)
    request = dict(model=settings.openai_model, response_format={"type": "json_object"},
                   messages=[{"role": "system", "content": SYSTEM_PROMPT + ("" if settings.llm_report_authz else NO_AUTHZ)},
                             {"role": "user", "content": prompt}])
    try:
        try:  # repeatable output where the model allows it
            resp = client.chat.completions.create(**request, temperature=0, seed=7)
        except Exception as exc:
            # Some models reject temperature/seed (HTTP 400): retry once without them. Anything else (auth, rate
            # limit, outage) is not retried here; the OpenAI client already retries 429/5xx with backoff.
            if getattr(exc, "status_code", None) != 400 or not re.search(r"temperature|seed", str(exc), re.I):
                raise
            resp = client.chat.completions.create(**request)
        data = json.loads(resp.choices[0].message.content or "{}")
    except Exception as exc:
        return LlmResult("", [], f"LLM review failed: {exc}", prompt, called=True)
    usage = getattr(resp, "usage", None)
    tokens = {"prompt_tokens": getattr(usage, "prompt_tokens", None),
              "completion_tokens": getattr(usage, "completion_tokens", None)} if usage else {}
    try:  # a malformed answer (a list, null, wrong field types) loses the AI part only, never the graph review
        if not isinstance(data, dict):
            raise ValueError(f"expected a JSON object, got {type(data).__name__}")
        report = normalize_report(data, cs)
        if not settings.llm_report_authz:
            report = drop_authz_items(report)
        found = report_findings(report, cs)
    except Exception as exc:
        return LlmResult("", [], f"LLM review failed: unexpected answer shape ({exc})", prompt, tokens, called=True)
    return LlmResult(report["overview"], found, None, prompt, tokens, called=True, report=report)


_AUTHZ = re.compile(r"authori[sz]|authenticat|access control|permission|role check|\bidor\b|insecure direct object", re.I)


def drop_authz_items(report: dict) -> dict:
    """Remove AI items about authorization / authentication (PRR_LLM_REPORT_AUTHZ=false, the default)."""
    out = dict(report)
    for key in _CATEGORY:
        out[key] = [it for it in report.get(key, []) if not _AUTHZ.search(f"{it.get('title', '')} {it.get('problem', '')}")]
    return out


def _text(v, limit: int = 2500) -> str:
    if isinstance(v, (dict, list, tuple)):
        v = json.dumps(v, ensure_ascii=False) if v else ""
    return str(v if v is not None else "").strip()[:limit]


def _list(v) -> list:
    """A list field of the model's answer: a single string becomes one item; anything else that is not a list is
    ignored (iterating a string would split it into characters)."""
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v.strip():
        return [v]
    return []


def _match_file(cs: ChangeSet, file: str):
    """Resolve a model-written path ('b/src/A.cs', '/src/A.cs', 'A.cs') to a changed file."""
    p = file.strip().strip("`'\"").replace("\\", "/")
    for prefix in ("b/", "a/", "/", "./"):
        if p.startswith(prefix):
            p = p[len(prefix):]
    hit = cs.file(p)
    if hit:
        return hit
    cands = [f for f in cs.files if f.path.endswith("/" + p) or p.endswith("/" + f.path)]
    if not cands:
        cands = [f for f in cs.files if f.path.rsplit("/", 1)[-1] == p.rsplit("/", 1)[-1]]
    return cands[0] if len(cands) == 1 else None


def _anchor(cs: ChangeSet, file: str, line) -> tuple[str, int]:
    f = _match_file(cs, file) if file else None
    if f is None or f.head_content is None:
        return "", 0
    try:
        ln = int(line or 0)
    except (TypeError, ValueError):
        ln = 0
    if ln and ln not in f.hunk_lines:  # 0 = about the file as a whole
        ln = min(f.added_lines, key=lambda x: abs(x - ln)) if f.added_lines else 0
    elif ln and ln not in f.added_lines and f.added_lines:
        # Models are often a line or two off; a context line next to a changed line means the changed line.
        near = min(f.added_lines, key=lambda x: abs(x - ln))
        if abs(near - ln) <= 2:
            ln = near
    return f.path, ln


_LAYER_ALIASES = [(re.compile(r"^(angular[\w\s-]*|web\s*app|webapp|ui|frontend)\s*:\s*", re.I), "Angular app: "),
                  (re.compile(r"^(web\s*api|webapi|api|\.net[\w\s]*|backend)\s*:\s*", re.I), "Web API: "),
                  (re.compile(r"^(database|db|sql[\w\s]*)\s*:\s*", re.I), "Database: ")]


def _layer_label(text: str) -> str:
    """Normalise "webapi: X" / "angular-webapp: X" to the layer names used everywhere else."""
    for rx, label in _LAYER_ALIASES:
        if rx.match(text):
            return rx.sub(label, text, count=1)
    return text


AI_MAX_ITEMS = 5


def normalize_report(data: dict, cs: ChangeSet) -> dict:
    """Validate the model output into a stable shape; drop anchors that aren't in the change."""
    if not isinstance(data, dict):
        data = {}
    def items(key: str, default_sev: str) -> list[dict]:
        out = []
        for it in _list(data.get(key)):
            if not isinstance(it, dict) or not _text(it.get("title")):
                continue
            sev = str(it.get("severity", default_sev)).lower()
            file, line = _anchor(cs, _text(it.get("file"), 500), it.get("line"))
            out.append({"title": _text(it.get("title"), 200), "severity": sev if sev in _SEV else default_sev,
                        "symbol": _text(it.get("symbol"), 200),
                        "problem": _text(it.get("problem") or it.get("explanation") or it.get("body")),
                        "impact": _text(it.get("impact"), 1200), "resolution": _text(it.get("resolution"), 1500),
                        "file": file, "line": line,
                        "affected": [_layer_label(_text(a, 200)) for a in _list(it.get("affected"))
                                     if isinstance(a, str) and _text(a)][:12]})
        return out[:15]

    verdict = str(data.get("verdict", "")).lower().strip()
    security = items("security", "high")
    blockers = [b for b in items("blockers", "high") if not any(_similar(b, s) for s in security)]
    regressions = []
    for r in items("regression_risks", "medium"):
        twin = next((x for x in security + blockers if _similar(r, x)), None) or next(
            (b for b in blockers if r["file"] and r["line"] and (r["file"], r["line"]) == (b["file"], b["line"])), None)
        if twin is None:
            regressions.append(r)
        else:  # same issue: keep one entry, but don't lose what the graph says it affects
            twin["affected"] = list(dict.fromkeys(twin["affected"] + r["affected"]))[:12]
    # Low-severity blockers / regression risks are advice, not something to act on in this PR: they go to "other
    # observations" (shown, never inline, never counted). Each list is capped so a chatty run can't flood the PR.
    observations = items("other_observations", "low")
    observations = [x for x in blockers + regressions if x["severity"] == "low"] + observations
    blockers = [x for x in blockers if x["severity"] != "low"][:AI_MAX_ITEMS]
    regressions = [x for x in regressions if x["severity"] != "low"][:AI_MAX_ITEMS]
    report = {
        "overview": _text(data.get("overview") or data.get("summary"), 3000),
        "verdict": verdict if verdict in VERDICTS else "needs attention",
        "verdict_reason": _text(data.get("verdict_reason"), 800),
        "security": security,
        "blockers": blockers,
        "regression_risks": regressions,
        "other_observations": observations[:AI_MAX_ITEMS * 2],
    }
    return report


def _words(it: dict) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", (it["title"] + " " + it["problem"]).lower())}


def _similar(a: dict, b: dict) -> bool:
    """Same issue reported in two sections (same anchor or heavily overlapping wording)."""
    wa, wb = _words(a), _words(b)
    overlap = len(wa & wb) / max(1, min(len(wa), len(wb)))
    return overlap >= 0.6 or (a["file"] and a["file"] == b["file"] and a["line"] == b["line"] and overlap >= 0.3)


NO_AUTHZ = """

Out of scope: do not report anything about authorization, authentication, roles, permissions or access control.
Those are verified elsewhere."""

_CATEGORY = {"security": "security", "blockers": "blocker", "regression_risks": "regression-risk"}
_STOP = {"that", "this", "with", "from", "when", "have", "will", "which", "does", "into", "should", "could"}


def _anchor_key(it: dict) -> str:
    """Identity of an AI finding that survives re-wording: the symbol it is about, else its key words."""
    if it.get("symbol"):
        return it["symbol"].lower()
    words = sorted({w for w in re.findall(r"[a-z]{4,}", it["title"].lower()) if w not in _STOP})[:5]
    return "|".join(words)


def report_findings(report: dict, cs: ChangeSet) -> list[Finding]:
    """Security issues, blockers and regression risks as findings (for inline comments and the risk score)."""
    out = []
    for key, category in _CATEGORY.items():
        for it in report.get(key, []):
            out.append(Finding(
                rule=f"ai-{category}", anchor_key=_anchor_key(it), severity=it["severity"], title=it["title"], message=it["problem"],
                repo=cs.role if it["file"] else "", file=it["file"], line=it["line"],
                evidence=[Evidence("", "", 0, a) for a in it.get("affected", [])],
                confidence=0.7, source="llm", category=category,
                resolution=it.get("resolution", ""), impact=it.get("impact", "")))
    return out
