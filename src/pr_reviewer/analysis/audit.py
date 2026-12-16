"""`prr audit`: references on the baseline (develop) that point at nothing.

A PR review only reports what that PR introduces, so a gap that reached develop (for example an Angular PR merged
before the Web API change it was waiting on) is never mentioned again. The audit lists every such reference in the
baseline graph, with a likely cause, so the team can decide which are real defects.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import asdict, dataclass

from ..graph.model import KnowledgeGraph

# Reference kind → (layer that must provide the target, what it means). Cross-layer kinds are always audited.
CROSS_LAYER = {
    "http": ("webapi", "Angular call to an API endpoint that does not exist"),
    "api_field": ("webapi", "Angular model field the API DTO does not return"),
    "ef_table": ("database", "EF Core entity with no matching table or view"),
    "ef_column": ("database", "EF Core property mapped to a column that does not exist"),
    "sql_proc": ("database", "stored procedure that does not exist"),
    "sql_table": ("database", "table that does not exist"),
    "sql_column": ("database", "column that does not exist"),
}
# Same-layer kinds, audited with --all.
SAME_LAYER = {
    "template": "template reads a property that does not exist on the model",
    "tsread": "code reads a property that does not exist on the model",
    "input": "template binds a child-component input that does not exist",
    "member": "C# code uses a member that does not exist",
}
LAYER_NAME = {"webapp": "Angular app", "webapi": "Web API", "database": "Database"}


@dataclass
class AuditItem:
    kind: str
    repo: str          # where the reference is
    provider: str      # layer that should provide the target
    file: str
    line: int
    source: str        # the referencing symbol
    target: str
    meaning: str
    cause: str         # likely cause, to help triage

    def to_dict(self) -> dict:
        return asdict(self)


_STATIC = re.compile(r"(\.(json|xml|txt|html?|js|css|svg|png|jpe?g|ico|woff2?|map|csv|xlsx?|pdf)$)|(^|/)\.well-known(/|$)",
                     re.IGNORECASE)


def not_an_api_call(url: str) -> bool:
    """`/appsettings.json`, `/assets/i18n/en.json`, `/.well-known/openid-configuration`: files, not Web API routes."""
    return bool(_STATIC.search((url or "").strip().rstrip("/")))


def _controllers(g: KnowledgeGraph) -> set[str]:
    """First route segment after `api/` of every endpoint (lower-case): the controllers the Web API has."""
    out = set()
    for n in g.nodes.values():
        if n.kind == "api_endpoint" and " " in n.id:
            segs = [s for s in n.id.split(" ", 1)[1].split("/") if s]
            if segs[:1] == ["api"]:
                segs = segs[1:]
            if segs and segs[0] != "{}":
                out.add(segs[0])
    return out


def _cause(kind: str, data: dict, target: str, repo: str, controllers: frozenset = frozenset()) -> str:
    if kind == "http":
        url = data.get("url") or ""
        if url != url.strip():
            return "URL has leading/trailing whitespace: the request goes to a different route (likely a bug)"
        segs = [s for s in url.split("/") if s]
        if not segs or all(s == "{}" for s in segs) or any(s.endswith("*") for s in segs):
            return "dynamic URL: built from runtime values, can't be checked statically"
        lits = [s for s in segs if s != "{}"]
        if lits and lits[0] in controllers:
            if len(lits) == 1:
                return f"the {lits[0]} controller has no action for this verb and route"
            return (f"the {lits[0]} controller exists but has no matching action (removed, renamed, commented out, "
                    f"different verb, or not merged yet)")
        return "no such controller in the Web API (removed, renamed, or not merged yet; or a dynamic controller segment)"
    if kind == "ef_table":
        return "maybe a keyless query type (fine), or the table was renamed or dropped"
    if kind in ("sql_table", "sql_column", "sql_proc") and repo == "database":
        return "object not defined in the database project (dropped, renamed, or created only by a deployment script)"
    if kind in ("sql_table", "sql_column", "sql_proc"):
        return "used from the Web API but not defined in the database project"
    if kind == "api_field":
        return "UI-only field, or the API DTO dropped / renamed it"
    if kind == "ef_column":
        return "column not in the database project (renamed or dropped), or a computed property missing [NotMapped]"
    return "not found in the graph"


def audit(g: KnowledgeGraph, include_same_layer: bool = False) -> list[AuditItem]:
    """With include_same_layer (--all) also same-layer gaps and calls to files rather than API routes."""
    out: list[AuditItem] = []
    seen: set[tuple] = set()
    controllers = frozenset(_controllers(g))
    for key, res in g.resolutions.items():
        if res.dst is not None:
            continue
        kind = key[1]
        src = g.nodes.get(key[0])
        if src is None or src.attrs.get("is_test"):
            continue
        if kind == "http" and not_an_api_call(res.ref.data.get("url", "")):
            if not include_same_layer:
                continue
        if kind in CROSS_LAYER:
            provider, meaning = CROSS_LAYER[kind]
            if src.repo == provider and not include_same_layer:
                continue  # e.g. a stored procedure referencing a missing table: same-layer, audited with --all
        elif include_same_layer and kind in SAME_LAYER:
            provider, meaning = src.repo, SAME_LAYER[kind]
        else:
            continue
        target = key[2] or res.ref.target
        line = res.ref.data.get("line") or src.line
        ident = (kind, src.repo, src.file, target)
        if ident in seen:
            continue
        seen.add(ident)
        out.append(AuditItem(kind, src.repo, provider, src.file, line, src.name, target, meaning,
                             _cause(kind, res.ref.data, target, src.repo, controllers)
                             if not (kind == "http" and not_an_api_call(res.ref.data.get("url", "")))
                             else "a static file or well-known URL, not a Web API route"))
    order = list(CROSS_LAYER) + list(SAME_LAYER)
    out.sort(key=lambda i: (order.index(i.kind), i.repo, i.file, i.line))
    return out


def render_text(items: list[AuditItem], baseline: dict) -> str:
    if not items:
        return "No unresolved references on the baseline."
    refs = ", ".join(f"{LAYER_NAME.get(r, r)} {(b or {}).get('commit', '')[:8]}" for r, b in baseline.items() if b)
    lines = [f"{len(items)} unresolved reference(s) on the baseline ({refs})", ""]
    for kind, n in Counter(i.kind for i in items).items():
        lines.append(f"  {n:5}  {kind:10} {CROSS_LAYER.get(kind, (None, SAME_LAYER.get(kind, '')))[1]}")
    current = None
    for i in items:
        if i.kind != current:
            current = i.kind
            lines += ["", f"[{i.kind}] {CROSS_LAYER.get(i.kind, (None, SAME_LAYER.get(i.kind, '')))[1]}"]
        lines.append(f"  {LAYER_NAME.get(i.repo, i.repo):11} {i.file}:{i.line}  {i.source} → `{i.target}`")
        lines.append(f"  {'':11} likely: {i.cause}")
    return "\n".join(lines)


def render_markdown(items: list[AuditItem], baseline: dict) -> str:
    refs = ", ".join(f"{LAYER_NAME.get(r, r)} `{(b or {}).get('commit', '')[:8]}`" for r, b in baseline.items() if b)
    out = ["## Baseline audit: unresolved references", "", f"Reviewed against: {refs}", ""]
    if not items:
        return "\n".join(out + ["No unresolved references."])
    out += ["| Kind | Count | Meaning |", "|---|---|---|"]
    for kind, n in Counter(i.kind for i in items).items():
        out.append(f"| `{kind}` | {n} | {CROSS_LAYER.get(kind, (None, SAME_LAYER.get(kind, '')))[1]} |")
    out += ["", "| Layer | Location | Reference | Target | Likely cause |", "|---|---|---|---|---|"]
    for i in items:
        out.append(f"| {LAYER_NAME.get(i.repo, i.repo)} | `{i.file}:{i.line}` | {i.source} | `{i.target}` | {i.cause} |")
    return "\n".join(out)
