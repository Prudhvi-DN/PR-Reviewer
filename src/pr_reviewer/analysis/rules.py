"""Deterministic breakage and defect-risk checks.

All rules compare the baseline graph (develop) with the 'develop + PR' graph, so
only problems the PR *introduces* are reported — pre-existing gaps in the graph
are identical on both sides and cancel out.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from typing import Iterable, Optional

from ..config import DATABASE, severity_rank
from ..graph.model import (
    CALLS, CONTAINS, DISPATCHES, FETCHES, HANDLED_BY, MAPS_FIELD, MAPS_TO, READS, REFERENCES, KnowledgeGraph, Node,
)
from ..indexers.sql import canonical_type, strip_comments
from .changeset import ChangeSet
from .diff import NodeChange
from .impact import Impact

_DOWNGRADE = {"critical": "high", "high": "medium", "medium": "low", "low": "info", "info": "info"}
# Ref kinds not checked by a compiler — breakage here only shows up at runtime.
_RUNTIME_ONLY = {"template", "tsread", "http", "api_field", "sql_table", "sql_column", "sql_proc", "ef_column", "ef_table"}
_KIND_LABEL = {
    "cs_property": "property", "cs_field": "field", "cs_method": "method", "cs_type": "type", "cs_enum": "enum", "api_endpoint": "API endpoint",
    "ts_prop": "property", "ts_method": "method", "ts_model": "model", "ts_class": "class", "ts_enum": "enum",
    "http_call": "HTTP call", "ng_template": "template", "db_table": "table", "db_column": "column",
    "db_proc": "stored procedure", "db_view": "view", "db_function": "function", "db_trigger": "trigger",
    "db_type": "table type", "db_type_column": "table type column",
}


_LAYER_NAMES = {"webapp": "Angular app", "webapi": "Web API", "database": "database", "devdb": "dev database"}


def _n(count: int, word: str) -> str:
    """'1 caller', '3 callers'."""
    return f"{count} {word}" + ("" if count == 1 else "s")


def _endpoint_successors(ctx: "RuleContext", target: Node) -> list[Node]:
    """The endpoint(s) the same controller action answers on now. A changed route or HTTP verb removes the old endpoint
    and adds a new one that points at the same action, so the developer can be told what replaced it."""
    out: list[Node] = []
    for e in ctx.g0.out_edges(target.id, HANDLED_BY):
        for back in ctx.g1.in_edges(e.dst, HANDLED_BY):
            n = ctx.g1.nodes.get(back.src)
            if n is not None and n.kind == "api_endpoint" and n.id != target.id and n not in out:
                out.append(n)
    return out


@dataclass
class Evidence:
    repo: str
    file: str
    line: int
    name: str
    note: str = ""


@dataclass
class Finding:
    rule: str
    severity: str
    title: str
    message: str
    repo: str = ""
    file: str = ""
    line: int = 0
    evidence: list[Evidence] = field(default_factory=list)
    confidence: float = 1.0
    source: str = "graph"   # graph | llm
    category: str = "breaking-change"
    resolution: str = ""    # the expected end state, in plain language (no code)
    impact: str = ""
    # True for a reference to another layer that is not in develop or any related PR: it may simply not be raised yet.
    pending: bool = False
    # Stable identity for findings whose title is free text (AI findings): file + symbol, not the model's wording.
    anchor_key: str = ""

    @property
    def fingerprint(self) -> str:
        ident = self.anchor_key or self.title
        return hashlib.sha1(f"{self.rule}|{self.repo}|{self.file}|{ident}".encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        return {**asdict(self), "fingerprint": self.fingerprint}


def label(n: Node) -> str:
    return f"{_KIND_LABEL.get(n.kind, n.kind)} `{_qualified(n)}`"


def cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _qualified(n: Node) -> str:
    owner = n.attrs.get("owner")
    return f"{owner}.{n.name}" if owner and n.kind in ("cs_property", "cs_field", "cs_method", "ts_prop", "ts_method") else n.name


def evidence_of(n: Node, note: str = "") -> Evidence:
    return Evidence(n.repo, n.file, n.line, _qualified(n), note)


class RuleContext:
    def __init__(self, g0: KnowledgeGraph, g1: KnowledgeGraph, changes: dict[str, NodeChange],
                 impact: Impact, cs: ChangeSet):
        self.g0, self.g1, self.changes, self.impact, self.cs = g0, g1, changes, impact, cs

    def in_pr(self, n: Node) -> bool:
        return n.repo == self.cs.role and n.file in self.cs.paths

    def node(self, nid: str) -> Optional[Node]:
        return self.g1.nodes.get(nid) or self.g0.nodes.get(nid)

    def anchor(self, ch: NodeChange) -> tuple[str, str, int]:
        """Where in the PR to attach a finding about this change."""
        if ch.change != "removed":
            return ch.node.repo, ch.node.file, ch.node.line
        if ch.renamed_to and ch.renamed_to in self.g1.nodes:
            n = self.g1.nodes[ch.renamed_to]
            return n.repo, n.file, n.line
        n = ch.node
        if n.kind in ("db_column", "db_table"):
            hit = self.search_added(rf"\b{re.escape(n.name.split('.')[-1])}\b", DATABASE)
            if hit:
                return DATABASE, hit[0], hit[1]
        f = self.cs.file(n.file) if n.repo == self.cs.role else None
        if f is not None and f.head_content is not None:
            code = _code_lines(f.head_content)
            added = [ln for ln in f.added_lines if 0 < ln <= len(code) and code[ln - 1].strip()]
            if added:
                return n.repo, n.file, min(added, key=lambda ln: abs(ln - n.line))
            # Nothing added (a pure deletion): the container's definition in the PR head, else the old line.
            parent = self.g0.parent(n.id)
            head_parent = self.g1.nodes.get(parent.id) if parent is not None else None
            if head_parent is not None and head_parent.file == n.file and head_parent.line:
                return n.repo, n.file, head_parent.line
            return n.repo, n.file, max(1, min(n.line or 1, len(code) or 1))
        return n.repo, n.file, n.line

    def search_added(self, pattern: str, role: str) -> Optional[tuple[str, int]]:
        if self.cs.role != role:
            return None
        rx = re.compile(pattern, re.I)
        for f in self.cs.files:
            if not f.head_content:
                continue
            lines = _code_lines(f.head_content) if f.path.lower().endswith(".sql") else f.head_content.splitlines()
            for ln in sorted(f.added_lines):
                if 0 < ln <= len(lines) and rx.search(lines[ln - 1]):
                    return f.path, ln
        return None

    def readers(self, nid: str, limit: int = 5) -> list[Node]:
        """Nodes that read/use `nid` in the PR graph (e.g. templates reading a TS prop)."""
        out = []
        for e in self.g1.in_edges(nid):
            if e.kind in (READS, MAPS_FIELD, CALLS, FETCHES) and e.src in self.g1.nodes:
                out.append(self.g1.nodes[e.src])
        return out[:limit]


def _code_lines(text: str) -> list[str]:
    """Lines of a SQL file with comments blanked (same line numbers), so text-search anchors skip comments."""
    return strip_comments(text).split("\n")


def _name_uncertain(*nodes: Optional[Node]) -> bool:
    """The property's JSON wire name could not be determined statically (attrs["json_name_unknown"])."""
    return any(n is not None and n.attrs.get("json_name_unknown") for n in nodes)


# ── rule 1: references that resolved on develop but not with this PR ────────

def broken_references(ctx: RuleContext) -> Iterable[Finding]:
    groups: dict[str, list[tuple]] = {}
    for key, res0 in ctx.g0.resolutions.items():
        if res0.dst is None or key[0] not in ctx.g1.nodes:
            continue
        res1 = ctx.g1.resolutions.get(key)
        if res1 is not None and res1.dst is not None:
            continue
        if res0.dst in ctx.g1.nodes:
            continue  # target still exists; resolution noise, not a removal
        src_change = ctx.changes.get(key[0])
        if res1 is None and src_change is not None and src_change.change == "modified":
            continue  # the dependent itself was updated in this PR and no longer references it
        groups.setdefault(res0.dst, []).append((key, res0))

    # A dropped table is one finding, not one per column: fold column references into their table.
    for dst_id in list(groups):
        node = ctx.g0.nodes.get(dst_id)
        table = ctx.g0.parent(dst_id) if node is not None and node.kind == "db_column" else None
        if table is not None and table.id not in ctx.g1.nodes:
            refs = groups.pop(dst_id)
            seen = {k for k, _ in groups.get(table.id, [])}
            groups.setdefault(table.id, []).extend(r for r in refs if r[0] not in seen)

    for dst_id, refs in groups.items():
        target = ctx.g0.nodes[dst_id]
        ch = ctx.changes.get(dst_id)
        repo, file, line = ctx.anchor(ch) if ch else (target.repo, target.file, target.line)
        srcs = [ctx.g1.nodes[k[0]] for k, _ in refs]
        cross = any(s.repo != target.repo for s in srcs)
        runtime = any(k[1] in _RUNTIME_ONLY for k, _ in refs)
        severity = "critical" if cross else "high" if runtime else "medium"
        if min(r.confidence for _, r in refs) < 0.7:
            severity = _DOWNGRADE[severity]
        if cross and _name_uncertain(target, ctx.g1.nodes.get(dst_id)):
            severity = _DOWNGRADE[severity]
        what = "was renamed" if ch and ch.renamed_to else "was removed"
        if ch and ch.renamed_to and ch.renamed_to in ctx.g1.nodes:
            what += f" to `{_qualified(ctx.g1.nodes[ch.renamed_to])}`"
        elif target.kind == "api_endpoint":
            successors = _endpoint_successors(ctx, target)
            if successors:
                what = "was replaced by " + " / ".join(f"`{_qualified(n)}`" for n in successors[:2])
        evidence = []
        for s in srcs[:15]:
            evidence.append(evidence_of(s, "still references it"))
            for r in ctx.readers(s.id, 3):
                if r.id != s.id:
                    evidence.append(evidence_of(r, f"uses {_qualified(s)}"))
        outside_ev = [e for e in evidence if e.file and not (e.repo == ctx.cs.role and e.file in ctx.cs.paths)]
        users = outside_ev or evidence
        n_files = len({(e.repo, e.file) for e in users})
        layers = sorted({_LAYER_NAMES.get(e.repo, e.repo) for e in users})
        where = f"{_n(n_files, 'file')} {'outside this PR ' if outside_ev else ''}"
        yield Finding(
            rule="broken-reference", severity=severity,
            title=f"{cap(label(target))} {what} but is still used",
            message=(f"{cap(label(target))} {what}, but {where.strip()} still {'uses' if n_files == 1 else 'use'} it "
                     f"({', '.join(layers)}). {'It' if n_files == 1 else 'They'} will fail "
                     f"{'at runtime' if runtime else 'to compile'} unless updated in this PR "
                     f"or a coordinated PR."),
            repo=repo, file=file, line=line, evidence=evidence,
            confidence=min(r.confidence for _, r in refs),
        )


# ── rule 2: new references that point at nothing ─────────────────────────────

_NEW_UNRESOLVED = {
    "http": ("high", "calls an API endpoint that does not exist"),
    "ef_column": ("high", "is mapped by EF Core to a column that does not exist"),
    "ef_table": ("low", "is an EF Core entity with no matching table or view (fine for keyless query types)"),
    "sql_table": ("high", "references a table that does not exist"),
    "sql_column": ("high", "references a column that does not exist"),
    "sql_proc": ("high", "executes a stored procedure that does not exist"),
    "api_field": ("medium", "is not returned by the API DTO"),
    "template": ("high", "is read in a template but does not exist on the model"),
    "tsread": ("medium", "reads a property that does not exist on the model"),
    "member": ("medium", "uses a member that does not exist"),
}


def new_unresolved(ctx: RuleContext) -> Iterable[Finding]:
    for key, res1 in ctx.g1.resolutions.items():
        if res1.dst is not None or key[1] not in _NEW_UNRESOLVED:
            continue
        res0 = ctx.g0.resolutions.get(key)
        if res0 is not None:
            continue  # pre-existing (or covered by broken_references)
        src = ctx.g1.nodes.get(key[0])
        if src is None:
            continue
        ch = ctx.changes.get(src.id)
        if ch is None and not ctx.in_pr(src):
            continue  # a ref from untouched code that never resolved
        severity, text = _NEW_UNRESOLVED[key[1]]
        target = key[2] or res1.ref.target
        line = res1.ref.data.get("line") or src.line
        if key[1] == "ef_table":
            # An entity with no table is fine for a keyless query type. But one that was mapped to a real table on the
            # baseline and no longer is (the table name was changed) fails at runtime: "Invalid object name".
            prior = next((r for k, r in ctx.g0.resolutions.items()
                          if k[0] == key[0] and k[1] == "ef_table" and r.dst is not None), None)
            old = ctx.g0.nodes.get(prior.dst) if prior is not None else None
            if old is not None:
                yield Finding(
                    rule="unresolved-ef_table", severity="high",
                    title=f"{cap(label(src))} is now mapped to table `{target}`, which does not exist",
                    message=f"{cap(label(src))} was mapped to the existing table `{old.name}` and now points at `{target}`, "
                            f"which is not in the develop + PR code graph. Every EF Core query or save on this entity "
                            f"fails at runtime with an invalid object name.",
                    repo=src.repo, file=src.file, line=line, evidence=[evidence_of(src), evidence_of(old, "table it was mapped to")],
                    category="breaking-change")
                continue
        named = target in label(src)          # "HTTP call GET /x calls an endpoint that does not exist: GET /x" says it twice
        yield Finding(
            rule=f"unresolved-{key[1]}", severity=severity,
            title=f"{cap(label(src))} {text}" + ("" if named else f": `{target}`"),
            message=f"{cap(label(src))} {text}" + ("" if named else f" (`{target}`)") + " in the develop + PR code graph.",
            repo=src.repo, file=src.file, line=line, evidence=[evidence_of(src)],
            category="breaking-change" if severity == "high" else "contract",
        )


# ── rule 3: contract changes with dependents ─────────────────────────────────

_TS_OF_CS = {
    **dict.fromkeys(["int", "long", "short", "byte", "decimal", "double", "float", "uint", "ulong", "int32", "int64"], "number"),
    **dict.fromkeys(["string", "guid", "datetime", "datetimeoffset", "dateonly", "timeonly", "char", "timespan"], "string"),
    "bool": "boolean", "boolean": "boolean",
}


def _ts_compatible(cs_type: str, ts_type: str) -> Optional[bool]:
    c = _TS_OF_CS.get(cs_type.rstrip("?").lower())
    t = ts_type.replace("| null", "").replace("| undefined", "").strip().lower()
    if c is None or t not in ("number", "string", "boolean", "date"):
        return None
    return c == t or (t == "date" and c == "string")


_VALUE_TYPES = {"int", "long", "short", "byte", "bool", "decimal", "double", "float", "datetime", "datetimeoffset",
                "guid", "timespan", "dateonly", "timeonly", "uint", "ulong", "ushort", "sbyte", "char"}


def _optional_additions(ch: NodeChange) -> list[str]:
    """Names of the parameters an endpoint gained, when that is its only change and callers may omit every one of
    them: a default value, a nullable type, or a non-body value type / string without [Required] / [BindRequired]
    (ASP.NET binds the default). [] when anything else changed (removed or retyped parameters, a new body, …)."""
    if ch.base is None:
        return []
    old = {p["name"]: p for p in ch.base.attrs.get("params", [])}
    new = {p["name"]: p for p in ch.node.attrs.get("params", [])}
    if any(k not in new or new[k]["type"] != v["type"] for k, v in old.items()):
        return []
    if ch.base.attrs.get("return_type") != ch.node.attrs.get("return_type"):
        return []
    added = [p for k, p in new.items() if k not in old]
    if not added:
        return []

    def optional(p: dict) -> bool:
        t = p.get("type", "").replace(" ", "")
        if p.get("required") or "FromBody" in p.get("from", []):
            return False
        return bool(p.get("default")) or t.endswith("?") or t.lower() in _VALUE_TYPES | {"string"}
    return [p["name"] for p in added] if all(optional(p) for p in added) else []


def _permission_convention(ctx: RuleContext) -> Optional[tuple[str, int, int]]:
    """(attribute, endpoints carrying it, all endpoints) when the API checks a permission on almost every endpoint
    with one attribute, e.g. [HasPermission]; None when there is no such house rule (or the baseline predates it)."""
    eps = [n for n in ctx.g0.nodes.values() if n.kind == "api_endpoint" and "attributes" in n.attrs
           and not n.attrs.get("is_test")]
    if len(eps) < 20:
        return None
    counts: dict[str, int] = {}
    for n in eps:
        for a in _endpoint_attrs(ctx.g0, n):
            if "permission" in a:
                counts[a] = counts.get(a, 0) + 1
    if not counts:
        return None
    attr, hits = max(counts.items(), key=lambda kv: kv[1])
    return (attr, hits, len(eps)) if hits / len(eps) >= 0.8 else None


def _endpoint_attrs(g, n: Node) -> set[str]:
    """Attributes on the action and on its controller class."""
    out = set(n.attrs.get("attributes", []))
    cls = n.attrs.get("controller_class")
    for t in g.nodes.values():
        if t.kind == "cs_type" and t.name == cls and t.file == n.file:
            out |= set(t.attrs.get("attributes", []))
            break
    return out


def missing_permission(ctx: RuleContext) -> Iterable[Finding]:
    """A new endpoint without the permission attribute that (nearly) every other endpoint has."""
    if ctx.cs.role != "webapi":
        return
    new_eps = [n for n in ctx.g1.nodes.values() if n.kind == "api_endpoint" and ctx.in_pr(n)
               and n.id not in ctx.g0.nodes and not n.attrs.get("is_test")]
    if not new_eps:
        return
    conv = _permission_convention(ctx)
    if conv is None:
        return
    attr, hits, total = conv
    shown = "".join(w.capitalize() for w in attr.split("_")) if "_" in attr else attr
    for n in new_eps:
        attrs = _endpoint_attrs(ctx.g1, n)
        if attr in attrs or "allowanonymous" in attrs:
            continue
        yield Finding("missing-permission", "high", f"New endpoint `{n.name}` has no permission check",
                      f"{hits} of {total} existing endpoints ({hits * 100 // total}%) check a permission with "
                      f"[{_HAS_PERMISSION_NAMES.get(attr, shown)}], on the action or its controller. `{n.name}` "
                      f"(`{n.attrs.get('controller_class')}.{n.attrs.get('action')}`) has none, so any signed-in "
                      f"user can call it.",
                      n.repo, n.file, n.line, category="security")


_HAS_PERMISSION_NAMES = {"haspermission": "HasPermission", "requirepermission": "RequirePermission"}


def contract_changes(ctx: RuleContext) -> Iterable[Finding]:
    for ch in ctx.changes.values():
        if ch.change != "modified":
            continue
        n = ch.node
        if n.kind == "cs_property" and n.attrs.get("json_ignore") and not (ch.base and ch.base.attrs.get("json_ignore")):
            yield from _json_ignored(ctx, ch)
        elif n.kind == "cs_property" and any(d.startswith("type") for d in ch.details):
            ts_props = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id, MAPS_FIELD) if e.src in ctx.g1.nodes]
            if not ts_props:
                continue
            compat = [_ts_compatible(n.attrs.get("core_type", ""), p.attrs.get("type", "")) for p in ts_props]
            severity = "high" if False in compat else "medium"
            if _name_uncertain(n, ch.base):
                severity = _DOWNGRADE[severity]
            ev = []
            for p in ts_props:
                ev.append(evidence_of(p, f"UI type `{p.attrs.get('type')}`"))
                ev += [evidence_of(r, "reads it") for r in ctx.readers(p.id, 3)]
            yield Finding("dto-type-change", severity, f"API contract change: {label(n)} {ch.details[0]}",
                          f"{cap(label(n))} changed ({'; '.join(ch.details)}). The Angular model(s) below "
                          f"consume this field{' with an incompatible type' if severity == 'high' else ''}.",
                          n.repo, n.file, n.line, ev, category="contract")
        elif n.kind == "api_endpoint":
            callers = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id, FETCHES) if e.src in ctx.g1.nodes]
            outside = [c for c in callers if not ctx.in_pr(c)]
            if outside:
                added = _optional_additions(ch)
                if added:   # only new parameters callers may omit: they keep working with the default value
                    yield Finding("endpoint-contract-change", "medium",
                                  f"Endpoint `{n.name}` has new optional parameter(s): existing callers still work",
                                  f"`{n.name}` gained {', '.join(f'`{p}`' for p in added)}. Callers may leave "
                                  f"{'it' if len(added) == 1 else 'them'} out (default value, nullable, or a value "
                                  f"type that binds to its default), so the {_n(len(outside), 'Angular call')} not "
                                  f"updated by this PR keep working and the server receives the default (0 / null). "
                                  f"Verify that the default is the intended behaviour.",
                                  n.repo, n.file, n.line, [evidence_of(c, "calls it without it") for c in outside],
                                  category="contract")
                    continue
                yield Finding("endpoint-contract-change", "high", f"Endpoint `{n.name}` changed its contract",
                              f"`{n.name}` changed ({'; '.join(ch.details)}) and is called from the Angular app "
                              f"in {_n(len(outside), 'place')} not updated by this PR.",
                              n.repo, n.file, n.line, [evidence_of(c, "calls it") for c in outside], category="contract")
        elif n.kind in ("cs_method", "ts_method") and ch.signature_changed:
            callers = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id) if e.kind in (CALLS, DISPATCHES)
                       and e.src in ctx.g1.nodes]
            for e in ctx.g1.in_edges(n.id, DISPATCHES):
                callers += [ctx.g1.nodes[x.src] for x in ctx.g1.in_edges(e.src, CALLS) if x.src in ctx.g1.nodes]
            outside = [c for c in callers if not ctx.in_pr(c)]
            if outside:
                yield Finding("signature-change", "medium", f"Signature of {label(n)} changed; callers not updated",
                              f"{cap(label(n))} changed {ch.details[0]}. {_n(len(outside), 'caller')} outside "
                              f"this PR may break or behave differently.",
                              n.repo, n.file, n.line, [evidence_of(c, "calls it") for c in outside[:15]],
                              category="contract")
        elif n.kind in ("cs_enum", "ts_enum") and ch.details:
            users = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id) if e.src in ctx.g1.nodes]
            ui = [m for m in ctx.g1.nodes.values() if m.kind == "ts_enum" and m.name == n.name] if n.kind == "cs_enum" else []
            if users or ui:
                removed = any("removed" in d for d in ch.details)
                yield Finding("enum-change", "high" if removed else "medium", f"Enum `{n.name}` {'; '.join(ch.details)}",
                              f"Enum `{n.name}` changed ({'; '.join(ch.details)}). Code that switches on or maps "
                              f"these values may not handle the change"
                              + (" — the Angular app has its own `" + n.name + "` enum to keep in sync." if ui else "."),
                              n.repo, n.file, n.line,
                              [evidence_of(u, "uses it") for u in (ui + users)[:15]], category="contract")
        elif n.kind == "db_type":
            yield from _table_type_change(ctx, ch)
        elif n.kind == "db_proc" and (proc_findings := list(_proc_contract(ctx, ch))):
            yield from proc_findings
        elif n.kind in ("db_proc", "db_view", "db_function"):
            callers = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id) if e.src in ctx.g1.nodes]
            outside = [c for c in callers if not ctx.in_pr(c)]
            if outside:
                yield Finding("db-object-change", "low", f"{cap(label(n))} changed; {_n(len(outside), 'caller')}",
                              f"The definition of {label(n)} changed. Verify the result shape and parameters still "
                              f"match what these callers expect.",
                              n.repo, n.file, n.line, [evidence_of(c, "uses it") for c in outside[:15]],
                              category="contract")


def _json_ignored(ctx: RuleContext, ch: NodeChange) -> Iterable[Finding]:
    """[JsonIgnore] added: the property disappears from the JSON contract even though the C# member (and the
    linker's maps_field edge from the TS model) still exist, so this is judged from the node attrs."""
    n = ch.node
    ts_props: dict[str, Node] = {}
    for g in (ctx.g1, ctx.g0):
        for e in g.in_edges(n.id, MAPS_FIELD):
            p = ctx.g1.nodes.get(e.src) or g.nodes.get(e.src)
            if p is not None:
                ts_props.setdefault(p.id, p)
    if not ts_props:
        return
    readers = {p.id: [r for r in ctx.readers(p.id, 5) if r.id != p.id] for p in ts_props.values()}
    cross = any(p.repo != n.repo for p in ts_props.values())
    severity = "critical" if cross and any(readers.values()) else "high"
    if _name_uncertain(n, ch.base):
        severity = _DOWNGRADE[severity]
    ev = []
    for p in ts_props.values():
        ev.append(evidence_of(p, "UI model field mapped to it"))
        ev += [evidence_of(r, f"reads {_qualified(p)}") for r in readers[p.id]]
    yield Finding("dto-json-ignore", severity, f"{cap(label(n))} is no longer serialized ([JsonIgnore]) but is still read",
                  f"{cap(label(n))} gained [JsonIgnore], so it is removed from the API's JSON. The Angular code below "
                  f"still reads the field and will get `undefined` at runtime.",
                  n.repo, n.file, n.line, ev, category="breaking-change")


def _proc_callers(ctx: RuleContext, n: Node) -> list[tuple[Node, dict]]:
    """Callers of a proc outside this PR, each with the call's ref data (params passed / result type) if known."""
    data: dict[str, dict] = {}
    for key, res in ctx.g1.resolutions.items():
        if res.dst == n.id and key[1] == "sql_proc":
            d = res.ref.data or {}
            if key[0] not in data or ("params" in d or "result_type" in d):
                data[key[0]] = d
    key = n.id[len("db:object:"):] if n.id.startswith("db:object:") else ""
    out, seen = [], set()
    for e in ctx.g1.in_edges(n.id):
        c = ctx.g1.nodes.get(e.src)
        if c is not None and c.id not in seen and not ctx.in_pr(c):
            seen.add(c.id)
            d = dict(data.get(c.id, {}))
            calls = (c.attrs.get("exec_params") or {}).get(key) if c.repo == DATABASE else None
            if calls and "params" not in d:
                d["calls"] = calls     # SQL caller: named parameters per EXEC (None for a positional call)
            out.append((c, d))
    return out


def _passed_sets(d: dict) -> Optional[list[set[str]]]:
    """Parameter names passed by each call of a caller, or None when not known (positional / unparsed)."""
    if "params" in d:
        return [{str(x).lstrip("@").lower() for x in d["params"]}]
    calls = d.get("calls")
    if calls and all(c is not None for c in calls):
        return [set(c) for c in calls]
    return None


def _type_props(ctx: RuleContext, type_name: str) -> Optional[set[str]]:
    short = type_name.split(".")[-1].split("<")[0]
    for t in ctx.g1.nodes.values():
        if t.kind == "cs_type" and (t.name == short or t.id.endswith("." + short)):
            return {c.name.lower() for c in ctx.g1.children(t.id) if c.kind in ("cs_property", "cs_field")}
    return None


def _proc_contract(ctx: RuleContext, ch: NodeChange) -> Iterable[Finding]:
    """Parameter-list and result-column changes of a stored procedure, judged against its callers."""
    n, b = ch.node, ch.base
    if b is None:
        return
    callers = _proc_callers(ctx, n)
    if not callers:
        return
    old_p, new_p = b.attrs.get("params"), n.attrs.get("params")
    if old_p is not None and new_p is not None:
        old_names = {p["name"] for p in old_p}
        new_names = {p["name"] for p in new_p}
        removed = sorted(old_names - new_names)
        required = sorted(p["name"] for p in new_p if p["name"] not in old_names and p.get("default") is None)
        if removed or required:
            broken, unknown = [], []
            for c, d in callers:
                passed_sets = _passed_sets(d)
                if passed_sets is None:
                    old = ctx.g0.nodes.get(c.id)
                    if (required and not removed and old is not None and old.sig == c.sig
                            and old.attrs.get("body") == c.attrs.get("body")):
                        # Parameters only added: a caller unchanged since the baseline can't pass one that did not exist
                        # then (by name it's rejected, by position it's one argument short), so it breaks even though
                        # its arguments are unknown. A rename is left to verify: a positional caller still works.
                        broken.append((c, [], required))
                    else:
                        unknown.append(c)
                    continue
                bad = sorted(set().union(*(p & set(removed) for p in passed_sets)))
                missing = sorted({x for p in passed_sets for x in required if x not in p})
                if bad or missing:
                    broken.append((c, bad, missing))
            change = "; ".join(filter(None, [f"removed/renamed: {', '.join('@' + x for x in removed)}" if removed else "",
                                             f"new required: {', '.join('@' + x for x in required)}" if required else ""]))
            if broken:
                ev = [evidence_of(c, "passes " + ", ".join("@" + x for x in bad) if bad else
                                  "does not pass " + ", ".join("@" + x for x in missing)) for c, bad, missing in broken]
                ev += [evidence_of(c, "calls it (parameters not known)") for c in unknown]
                yield Finding("db-proc-params-change", "high",
                              f"{cap(label(n))} parameter list changed; {_n(len(broken), 'caller')} {'breaks' if len(broken) == 1 else 'break'}",
                              f"The parameters of {label(n)} changed ({change}). These callers still pass the old "
                              f"parameters and will fail at runtime: "
                              + ", ".join(f"`{_qualified(c)}`" for c, _, _ in broken) + ".",
                              n.repo, n.file, n.line, ev[:15], category="breaking-change")
            elif unknown:
                yield Finding("db-proc-params-change", "medium",
                              f"{cap(label(n))} parameter list changed; verify {_n(len(unknown), 'caller')}",
                              f"The parameters of {label(n)} changed ({change}). The parameters these callers pass "
                              f"could not be determined; verify each still matches.",
                              n.repo, n.file, n.line, [evidence_of(c, "calls it") for c in unknown[:15]],
                              category="breaking-change")
    old_o, new_o = b.attrs.get("outputs"), n.attrs.get("outputs")
    if old_o is not None and new_o is not None and "*" not in old_o + new_o:
        gone = [c for c in old_o if c not in new_o]
        if gone:
            broken, unknown = [], []
            for c, d in callers:
                props = _type_props(ctx, d["result_type"]) if d.get("result_type") else None
                if props is not None:            # C# caller whose result type is known: judged exactly
                    hit = [x for x in gone if x in props]
                    if hit:
                        broken.append((c, d["result_type"], hit))
                else:                            # C# caller without a known result type, or a SQL caller
                    unknown.append(c)
            cols = ", ".join(gone)
            # Several result-set SELECTs (IF … ELSE branches, multiple result sets): which one a caller maps can't
            # be told statically, so a column "gone" from the one picked is only something to verify.
            ambiguous = bool(b.attrs.get("outputs_ambiguous") or n.attrs.get("outputs_ambiguous"))
            if broken and ambiguous:
                unknown = [c for c, _, _ in broken] + unknown
                broken = []
            if broken:
                ev = [evidence_of(c, f"maps results to {rt}.{', '.join(hit)}") for c, rt, hit in broken]
                yield Finding("db-proc-result-change", "high",
                              f"{cap(label(n))} no longer returns column(s) {cols} that callers map",
                              f"{cap(label(n))} stopped returning {cols} (result columns: {', '.join(old_o)} → "
                              f"{', '.join(new_o)}). Callers map these columns onto properties of "
                              + ", ".join(sorted({f'`{rt}`' for _, rt, _ in broken}))
                              + ", which will silently stay empty or fail.",
                              n.repo, n.file, n.line, ev[:15], category="breaking-change")
            elif unknown:
                yield Finding("db-proc-result-change", "medium",
                              f"{cap(label(n))} result columns changed; verify {_n(len(unknown), 'caller')}",
                              f"{cap(label(n))} no longer returns {cols} (result columns: {', '.join(old_o)} → "
                              f"{', '.join(new_o)}). Verify the callers below do not read these columns."
                              + (" The procedure returns different result sets on different paths, so which one a "
                                 "caller maps could not be determined." if ambiguous else ""),
                              n.repo, n.file, n.line, [evidence_of(c, "reads its results") for c in unknown[:15]],
                              category="breaking-change")


def _table_type_change(ctx: RuleContext, ch: NodeChange) -> Iterable[Finding]:
    """A user-defined table type (TVP) changed: procs taking it and their callers must send the new shape."""
    n = ch.node
    if ch.change != "modified":
        return
    procs = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id, REFERENCES) if e.src in ctx.g1.nodes]
    if not procs:
        return
    callers: list[Node] = []
    for p in procs:
        callers += [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(p.id) if e.src in ctx.g1.nodes]
    added_required = any(c.change == "added" and not c.renamed_from and ctx.g1.parent(c.id) is not None
                         and ctx.g1.parent(c.id).id == n.id and not c.node.attrs.get("nullable")
                         and c.node.attrs.get("default") is None for c in ctx.changes.values()
                         if c.node.kind == "db_type_column")
    breaking = added_required or any(d.startswith(("columns removed", "column ")) for d in ch.details)
    ev = [evidence_of(p, "takes it as a parameter") for p in procs] + \
         [evidence_of(c, "calls a procedure that takes it") for c in callers if not ctx.in_pr(c)]
    yield Finding("db-object-change", "medium" if breaking else "low",
                  f"{cap(label(n))} changed; {_n(len(procs), 'procedure')}, {_n(len(callers), 'caller')}",
                  f"{cap(label(n))} changed ({'; '.join(ch.details)}). Procedures that take it as a table-valued "
                  f"parameter, and the code that builds the rows for them, must use the new columns.",
                  n.repo, n.file, n.line, ev[:15], category="contract")


# ── rule 4: database migration risks (structure only; data is not inspected) ─

_INT_RANK = {"tinyint": 1, "smallint": 2, "int": 3, "bigint": 4}


def _narrowing(old: str, new: str) -> Optional[str]:
    po, pn = re.match(r"(\w+)(?:\((\w+)(?:,(\d+))?\))?", old.lower()), re.match(r"(\w+)(?:\((\w+)(?:,(\d+))?\))?", new.lower())
    if not po or not pn:
        return None
    to, tn = po.group(1), pn.group(1)
    if to in _INT_RANK and tn in _INT_RANK and _INT_RANK[tn] < _INT_RANK[to]:
        return f"{old} → {new} can overflow"
    if to.endswith("char") and tn.endswith("char"):
        lo, ln = po.group(2), pn.group(2)
        if to.startswith("n") and not tn.startswith("n"):
            return f"{old} → {new} drops Unicode support"
        if lo and ln and lo != "max" and ln != "max" and int(ln) < int(lo):
            return f"{old} → {new} can truncate values"
        if lo == "max" and ln != "max":
            return f"{old} → {new} can truncate values"
    if to in ("decimal", "numeric") and tn in ("decimal", "numeric"):
        if (int(pn.group(2) or 18) < int(po.group(2) or 18)) or (int(pn.group(3) or 0) < int(po.group(3) or 0)):
            return f"{old} → {new} reduces precision/scale"
    if re.sub(r"\(.*", "", to) != re.sub(r"\(.*", "", tn):
        return f"{old} → {new} changes the data type family"
    return None


_TYPE_PARTS = re.compile(r"(\w+)(?:\((\w+)(?:,(\d+))?\))?")
_CHARS = ("char", "varchar", "nchar", "nvarchar")


def _widening(old: str, new: str) -> bool:
    """True when every value of `old` fits `new` unchanged (longer strings, bigger ints, more precision...)."""
    po, pn = _TYPE_PARTS.match(old.lower()), _TYPE_PARTS.match(new.lower())
    if not po or not pn:
        return False
    to, tn = po.group(1), pn.group(1)
    if to in _INT_RANK and tn in _INT_RANK:
        return _INT_RANK[tn] > _INT_RANK[to]
    if to in _INT_RANK and tn in ("decimal", "numeric"):
        digits = {"tinyint": 3, "smallint": 5, "int": 10, "bigint": 19}[to]
        return int(pn.group(2) or 18) - int(pn.group(3) or 0) >= digits
    if to in _CHARS and tn in _CHARS:
        if to.startswith("n") and not tn.startswith("n"):
            return False
        lo, ln = po.group(2) or "1", pn.group(2) or "1"
        return ln == "max" or (lo != "max" and int(ln) >= int(lo))
    if to in ("decimal", "numeric") and tn in ("decimal", "numeric"):
        p0, s0, p1, s1 = int(po.group(2) or 18), int(po.group(3) or 0), int(pn.group(2) or 18), int(pn.group(3) or 0)
        return s1 >= s0 and p1 - s1 >= p0 - s0
    if (to, tn) in {("smalldatetime", "datetime"), ("smalldatetime", "datetime2"), ("datetime", "datetime2"),
                    ("real", "float"), ("smallmoney", "money"), ("date", "datetime2")}:
        return True
    return False


_CS_OF_SQL = {
    "int": {"int", "int32"}, "bigint": {"long", "int64"}, "smallint": {"short", "int16"}, "tinyint": {"byte"},
    "bit": {"bool", "boolean"}, "decimal": {"decimal"}, "numeric": {"decimal"}, "money": {"decimal"},
    "smallmoney": {"decimal"}, "float": {"double"}, "real": {"float", "single"},
    **dict.fromkeys(["char", "varchar", "nchar", "nvarchar", "text", "ntext", "xml"], {"string"}),
    "uniqueidentifier": {"guid"}, "date": {"datetime", "dateonly"},
    **dict.fromkeys(["datetime", "datetime2", "smalldatetime"], {"datetime"}),
    "datetimeoffset": {"datetimeoffset"}, "time": {"timespan", "timeonly"},
}
_CS_VALUE_TYPES = {"int", "int32", "long", "int64", "short", "int16", "byte", "bool", "boolean", "decimal", "double",
                   "float", "single", "guid", "datetime", "dateonly", "datetimeoffset", "timespan", "timeonly"}


def _cs_core(p: Node) -> str:
    return (p.attrs.get("core_type") or p.attrs.get("type") or "").rstrip("?").split(".")[-1].lower()


def _ef_mismatch(p: Node, old_sql: str, new_sql: str) -> bool:
    """The EF property type matched the old column type but cannot hold the new one."""
    core = _cs_core(p)
    o = _CS_OF_SQL.get(_TYPE_PARTS.match(old_sql.lower()).group(1) if old_sql else "")
    nw = _CS_OF_SQL.get(_TYPE_PARTS.match(new_sql.lower()).group(1) if new_sql else "")
    return bool(core and o and nw and core in o and core not in nw)


def _ef_value_type(p: Node) -> bool:
    t = p.attrs.get("type") or ""
    return not t.endswith("?") and not p.attrs.get("nullable") and _cs_core(p) in _CS_VALUE_TYPES


def _writers(ctx: RuleContext, table: str, column: str) -> list[Node]:
    """SQL objects / C# methods that INSERT into `table` without listing `column`."""
    out = []
    for n in ctx.g1.nodes.values():
        ins = n.attrs.get("sql_inserts", {})
        if table in ins and (ins[table] == ["*"] or column not in ins[table]):
            out.append(n)
    return out


def _ef_entity_for(ctx: RuleContext, table_id: str) -> list[Node]:
    return [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(table_id, MAPS_TO) if e.src in ctx.g1.nodes]


def db_migration_risks(ctx: RuleContext) -> Iterable[Finding]:
    for ch in ctx.changes.values():
        n = ch.node
        if n.kind == "db_column" and ch.change == "modified":
            old, new = ch.base.attrs, n.attrs
            deps = [ctx.g1.nodes[e.src] for e in ctx.g1.in_edges(n.id) if e.src in ctx.g1.nodes]
            ev = [evidence_of(d, "depends on this column") for d in deps[:10]]
            if old.get("nullable") and not new.get("nullable"):
                yield Finding("db-not-null", "high", f"`{n.name}` changed to NOT NULL",
                              f"`{n.name}` becomes NOT NULL. The migration fails if any production row is NULL "
                              f"(dev data is not representative). Backfill NULLs first, or add a DEFAULT. "
                              f"**Verify in production before deploying.**",
                              n.repo, n.file, n.line, ev, category="migration-risk")
            ef_props = [d for d in deps if d.kind == "cs_property"]
            if not old.get("nullable") and new.get("nullable"):
                strict = [p for p in ef_props if _ef_value_type(p)]
                if strict:
                    yield Finding("db-null-allowed", "medium", f"`{n.name}` now allows NULL; EF property is non-nullable",
                                  f"`{n.name}` becomes nullable, but the EF Core properties below are non-nullable value "
                                  f"types: reading a NULL row will throw.",
                                  n.repo, n.file, n.line, [evidence_of(p, f"type `{p.attrs.get('type')}`") for p in strict],
                                  category="migration-risk")
            type_changed = canonical_type(old.get("type")) != canonical_type(new.get("type"))
            if type_changed and _widening(old.get("type", ""), new.get("type", "")):
                bad = [p for p in ef_props if _ef_mismatch(p, old.get("type", ""), new.get("type", ""))]
                if bad:
                    yield Finding("db-type-change", "medium", f"`{n.name}` type change: {old.get('type')} → {new.get('type')}",
                                  "Widening is safe for the data, but the EF Core property type no longer matches the "
                                  "column; reads will fail or overflow. Update the mapped property type.",
                                  n.repo, n.file, n.line, [evidence_of(p, f"EF type `{p.attrs.get('type')}`") for p in bad],
                                  category="migration-risk")
                elif ef_props:
                    yield Finding("db-type-change", "info", f"`{n.name}` widened: {old.get('type')} → {new.get('type')}",
                                  "Widening keeps every existing value; the mapped types below remain compatible.",
                                  n.repo, n.file, n.line, ev, category="migration-risk")
            elif type_changed:
                why = _narrowing(old.get("type", ""), new.get("type", ""))
                if why or ef_props:
                    yield Finding("db-type-change", "high" if why else "medium", f"`{n.name}` type change: {old.get('type')} → {new.get('type')}",
                                  (f"{why}. " if why else "") + "Check production values and every mapping below "
                                  "(EF property types, procs, UI models).",
                                  n.repo, n.file, n.line, ev, category="migration-risk")
            if old.get("default") is not None and new.get("default") is None and not new.get("nullable"):
                writers = _writers(ctx, new["table"], n.name.split(".")[-1].lower())
                if writers:
                    yield Finding("db-default-removed", "high", f"DEFAULT removed from NOT NULL column `{n.name}`",
                                  "INSERTs that omit this column relied on the default and will now fail.",
                                  n.repo, n.file, n.line, [evidence_of(w, "inserts without this column") for w in writers],
                                  category="migration-risk")
        elif n.kind == "db_column" and ch.change == "added" and not ch.renamed_from:
            table = n.attrs["table"]
            if f"db:table:{table}" not in ctx.g0.nodes:
                continue  # brand-new table
            if not n.attrs.get("nullable") and n.attrs.get("default") is None and not n.attrs.get("identity") \
                    and not n.attrs.get("computed"):
                col = n.name.split(".")[-1].lower()
                writers = _writers(ctx, table, col)
                ef = _ef_entity_for(ctx, f"db:table:{table}")
                ev = [evidence_of(w, "INSERT does not supply this column") for w in writers]
                ev += [evidence_of(e, "EF entity has no property for this column") for e in ef
                       if not any(c.dst == n.id for p in ctx.g1.children(e.id) for c in ctx.g1.out_edges(p.id, MAPS_TO))]
                yield Finding("db-not-null-add", "high", f"NOT NULL column `{n.name}` added without a DEFAULT",
                              f"Adding `{n.name}` as NOT NULL without a DEFAULT fails if `{table}` has rows in "
                              f"production, and every INSERT that doesn't supply it will fail afterwards.",
                              n.repo, n.file, n.line, ev, category="migration-risk")
        elif n.kind == "db_table" and ch.change == "modified":
            for d in ch.details:
                if d.startswith("unique added"):
                    yield Finding("db-unique-add", "medium", f"Unique constraint on `{n.name}`: {d[len('unique added: '):]}",
                                  "Creating a unique constraint/index fails if production already contains duplicates. "
                                  "**Verify in production**; dev data is not representative.",
                                  *_table_anchor(ctx, n), category="migration-risk")
                elif d.startswith("foreign key added"):
                    yield Finding("db-fk-add", "medium", f"Foreign key on `{n.name}`: {d[len('foreign key added: '):]}",
                                  "Adding a checked foreign key fails if production has orphan rows. **Verify in production.**",
                                  *_table_anchor(ctx, n), category="migration-risk")
        elif n.kind in ("db_column", "db_table") and ch.change == "removed" and not ch.renamed_to:
            if not any(e for e in ctx.g0.in_edges(n.id) if e.kind != "contains"):
                repo, file, line = ctx.anchor(ch)
                yield Finding("db-drop", "low", f"{cap(label(n))} dropped",
                              f"No code in the graph uses {label(n)}, but drops are irreversible. Confirm no reports, "
                              f"ETL jobs or other services read it, and that a backup/rollback plan exists.",
                              repo, file, line, category="migration-risk")


LAYER_LABEL = {"webapp": "Angular app", "webapi": "Web API", "database": "database"}
_USE_NOTE = {"cs_property": "EF Core property mapped to it", "cs_type": "EF Core entity mapped to it",
             "db_proc": "procedure that uses it", "db_view": "view that uses it", "db_function": "function that uses it",
             "db_trigger": "trigger that uses it"}


def _users_of(ctx: RuleContext, node: Node) -> list[Node]:
    """Code (EF mappings, procedures, views, …) that uses a column or table, other than its own definition."""
    out, seen = [], set()
    for e in ctx.g1.in_edges(node.id):
        u = ctx.g1.nodes.get(e.src)
        if e.kind == CONTAINS or u is None or u.id in seen or u.kind in ("db_table", "db_column"):
            continue
        seen.add(u.id)
        out.append(u)
    return out


def script_data_loss(ctx: RuleContext) -> Iterable[Finding]:
    """Destructive statements a PR adds to a deployment script whose effect the schema graph does not show. In the
    SSDT layout a release / pre- or post-deploy script never overrides an object that has a definition file, so the
    graph keeps the definition, yet the script still runs against production and can lose data."""
    if ctx.cs.role != DATABASE:
        return
    from ..builder import pr_sql_ops       # local import: builder → linkers/indexers only, no cycle at load time
    from ..indexers import index_file
    for f in ctx.cs.files:
        if f.status == "deleted" or not f.head_content or not f.path.lower().endswith(".sql"):
            continue
        try:
            ops = pr_sql_ops(f, index_file(DATABASE, f.path, f.head_content).extra.get("ops", []))
        except Exception:  # noqa: BLE001 - an unparsable script must not stop the review
            continue
        for op in ops:
            kind, table = op["op"], op.get("table", "")
            tnode = ctx.g1.nodes.get(f"db:table:{table}")
            if tnode is None:
                continue
            what = why = ""
            if kind == "drop_table":
                what, why = f"drops table `{tnode.name}`", "every row in it is deleted"
            elif kind == "drop_column":
                col = ctx.g1.nodes.get(f"db:column:{table}.{op['column']}")
                if col is not None:
                    what, why = f"drops column `{col.name}`", "its values are deleted"
            elif kind == "alter_column":
                col = ctx.g1.nodes.get(f"db:column:{table}.{op['column']['name'].lower()}")
                if col is not None:
                    old_t, new_t = col.attrs.get("type", ""), op["column"]["type"]
                    if canonical_type(old_t) != canonical_type(new_t) and not _widening(old_t, new_t):
                        what = f"changes column `{col.name}` from {old_t} to {new_t}"
                        why = _narrowing(old_t, new_t) or "existing values may not convert"
                    elif col.attrs.get("nullable") and not op["column"].get("nullable"):
                        what, why = f"makes column `{col.name}` NOT NULL", "the statement fails if any row is NULL"
            if not what:
                continue
            target = col if kind in ("drop_column", "alter_column") and col is not None else tnode
            users = _users_of(ctx, target) if kind in ("drop_column", "drop_table") else []
            if users:
                layers = sorted({LAYER_LABEL.get(u.repo, u.repo) for u in users})
                yield Finding("db-script-data-loss", "high", f"Deployment script {what}, which {_n(len(users), 'place')} still use",
                              f"`{f.path}` {what}: {why}. {_n(len(users), 'place')} in the {' and '.join(layers)} still "
                              f"use it (listed below), so they fail once the script runs: EF Core queries on the entity "
                              f"stop working and procedures that read it error. The object's definition file is "
                              f"unchanged, so it still shows it.",
                              DATABASE, f.path, op.get("line", 0),
                              [evidence_of(u, _USE_NOTE.get(u.kind, "uses it")) for u in users[:15]],
                              category="migration-risk")
                continue
            yield Finding("db-script-data-loss", "medium", f"Deployment script {what}",
                          f"`{f.path}` {what}: {why}. The object's definition is unchanged, so the schema graph does "
                          f"not show this, but the script runs against production. **Verify the data and that this "
                          f"is intended** (and keep the definition file in sync).",
                          DATABASE, f.path, op.get("line", 0), [evidence_of(tnode, "defined here")],
                          category="migration-risk")


def _table_anchor(ctx: RuleContext, n: Node) -> tuple[str, str, int, list]:
    hit = ctx.search_added(r"\b(UNIQUE|FOREIGN\s+KEY|REFERENCES)\b", DATABASE)
    if hit:
        return DATABASE, hit[0], hit[1], []
    return n.repo, n.file, n.line, []


RULES = [broken_references, new_unresolved, contract_changes, db_migration_risks, script_data_loss, missing_permission]


# ── expected resolutions (what must be true once fixed — no code) ─────────

_THING = {
    "http": "an existing API endpoint with the same HTTP method and route",
    "ef_column": "an existing column in the database schema",
    "ef_table": "an existing table or view",
    "sql_table": "an existing table or view",
    "sql_column": "an existing column of the referenced table",
    "sql_proc": "an existing stored procedure",
    "api_field": "a property the API actually returns on that DTO",
    "template": "an existing property of the model bound in the template",
    "tsread": "an existing property of the model",
    "member": "an existing member of that type",
}


def _ticks(text: str) -> list[str]:
    return re.findall(r"`([^`]+)`", text)


def _layers(f: Finding) -> str:
    names = {"webapp": "Angular app", "webapi": "Web API", "database": "database", "devdb": "dev database"}
    layers = sorted({names.get(e.repo, e.repo) for e in f.evidence if e.repo})
    return ", ".join(layers)


_ADD = {
    "http": "the endpoint to the Web API",
    "ef_column": "the column to the database",
    "ef_table": "the table to the database",
    "sql_table": "the table to the database",
    "sql_column": "the column to the database",
    "sql_proc": "the stored procedure to the database",
    "api_field": "the field to the API DTO",
    "template": "the property to the model",
    "tsread": "the property to the model",
    "member": "the member to the type",
}


def resolution_for(f: Finding) -> str:
    """What the developer should do, written as an instruction."""
    t = _ticks(f.title)
    sym = t[0] if t else "the changed symbol"
    where = f" ({_layers(f)})" if _layers(f) else ""
    r = f.rule
    if r == "broken-reference":
        if "was replaced by" in f.title and len(t) > 1:
            return (f"Point the callers listed under affected areas{where} at `{t[1]}`, or keep `{sym}` until they have "
                    f"moved.")
        if "renamed" in f.title and len(t) > 1:
            return (f"Update every reference to `{sym}` listed under affected areas{where} to `{t[1]}`, or keep `{sym}` "
                    f"until all consumers have moved.")
        return (f"Update or remove the code that still uses `{sym}` (listed under affected areas{where}) in this change "
                f"or a coordinated change, or keep `{sym}`.")
    if r.startswith("unresolved-"):
        target = t[-1] if t else "the reference"
        add = _ADD.get(r[len("unresolved-"):], "the missing definition")
        return (f"Add {add} as `{target}` in this change or a related pull request, or correct the reference in "
                f"`{f.file}`.")
    if r == "dto-type-change":
        return f"Change the Angular properties that read `{sym}` to the new type, or keep the previous type in the API."
    if r == "endpoint-contract-change":
        return f"Update the Angular callers of `{sym}` to the new contract, or keep the endpoint backward compatible."
    if r == "signature-change":
        return (f"Update every caller of `{sym}` listed under affected areas to the new signature, or keep the previous "
                f"signature as an overload.")
    if r == "enum-change":
        return f"Update every switch, mapping and UI enum that uses `{sym}` so it handles the added or removed values."
    if r == "db-object-change":
        return f"Check that the callers listed under affected areas still get the parameters and result shape they expect from `{sym}`."
    if r == "db-proc-params-change":
        return (f"Update every caller of `{sym}` listed under affected areas to pass the new parameters, or give the new "
                f"parameters default values.")
    if r == "db-proc-result-change":
        return (f"Keep every column of `{sym}` that its callers map, or update the callers' result types in this change "
                f"or a coordinated change.")
    if r == "dto-json-ignore":
        return f"Remove `[JsonIgnore]` from `{sym}`, or stop the Angular code from reading it."
    if r == "db-null-allowed":
        return f"Make the EF Core properties mapped to `{sym}` nullable, or keep the column NOT NULL."
    if r == "db-not-null":
        return (f"Backfill existing NULL values in `{sym}` (or add a DEFAULT) before applying NOT NULL, and check it "
                f"against production data.")
    if r == "db-type-change":
        return (f"Check that existing production values of `{sym}` fit the new type, and update every mapping of the "
                f"column (EF Core property types, stored procedures, Angular models).")
    if r == "db-default-removed":
        return f"Make every INSERT listed under affected areas supply `{sym}` explicitly, or keep the DEFAULT."
    if r == "db-not-null-add":
        return (f"Add `{sym}` as nullable or with a DEFAULT (backfill, then constrain), and make every INSERT and EF "
                f"Core entity listed under affected areas supply a value for it.")
    if r == "db-unique-add":
        return "Check production data for duplicates in the constrained columns before deploying the migration."
    if r == "db-fk-add":
        return "Check production data for orphan rows before creating the foreign key."
    if r == "missing-permission":
        return (f"`{sym}` carries the same permission attribute as the other endpoints, with the permission of its "
                f"feature, or [AllowAnonymous] if it is meant to be public.")
    if r == "sqlproj-missing":
        return (f"`{sym}` is listed in the database project (.sqlproj) as a Build item, so it is compiled and "
                f"deployed with the rest of the schema.")
    if r == "db-script-data-loss":
        return ("Confirm the destructive statement is intended and checked against production data, and make the "
                "object's definition file show the same change.")
    if r == "db-drop":
        return f"Confirm that no report, ETL job or external service reads `{sym}`, and have a rollback plan for the drop."
    if r == "committed-secret":
        return (f"Remove the credentials from `{f.file}`, load them from user secrets, environment or pipeline variables, "
                f"or Azure Key Vault, and rotate the exposed values.")
    return ""


def impact_for(f: Finding) -> str:
    places = [e for e in f.evidence if e.name]
    if not places:
        return ""
    files = {(e.repo, e.file) for e in places if e.file}
    n = len(files) or len(places)
    return f"{_n(n, 'file')} in the {_layers(f) or 'codebase'} {'is' if n == 1 else 'are'} affected."


def run_rules(ctx: RuleContext) -> list[Finding]:
    findings: list[Finding] = []
    seen: set[str] = set()
    for rule in RULES:
        for f in rule(ctx):
            if f.fingerprint not in seen:
                seen.add(f.fingerprint)
                f.resolution = f.resolution or resolution_for(f)
                f.impact = f.impact or impact_for(f)
                findings.append(f)
    findings.sort(key=lambda f: (severity_rank(f.severity), f.repo, f.file, f.line))
    return findings
