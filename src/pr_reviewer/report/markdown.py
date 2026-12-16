"""Markdown rendering for pull-request comments (Azure DevOps and GitHub).

The summary comment is meant to be read in under a minute. Verdict and numbers come first, then
what must be fixed (each finding is three short lines: what, why, fix), then what to verify, then
one folded "Details" block. Near-identical findings are merged ("3 stored procedures not found"
instead of three separate entries). Inline comments on a code line carry the longer explanation, so
the summary never repeats it. No emojis and no code blocks.
"""
from __future__ import annotations

import re
from collections import defaultdict

SUMMARY_MARKER = "<!-- prr:summary -->"
SEVERITY = {"critical": "Critical", "high": "High", "medium": "Medium", "low": "Low", "info": "Info"}
_ORDER = ["critical", "high", "medium", "low", "info"]

MAX_FIX_ENTRIES = 8        # findings written out under "To fix"; the rest are folded
MAX_VERIFY_LINES = 3       # "To verify" items written out one by one; more become a table
MAX_LISTED = 40            # lines inside a folded list
MAX_CHARS = 12000          # hard ceiling (GitHub allows 65,536, Azure DevOps 150,000)

# Rules whose findings can be merged when they hit the same file: label, what is wrong, how to fix.
_MERGE = {
    "unresolved-sql_proc": ("Stored procedures not found", "Called but not defined in develop or this PR",
                            "Define them in this PR or a coordinated database change, or correct the names."),
    "unresolved-sql_table": ("Tables not found", "Referenced but not defined in develop or this PR",
                             "Define them in this PR or a coordinated database change, or correct the names."),
    "unresolved-sql_column": ("Columns not found", "Referenced but not defined in develop or this PR",
                              "Add the columns in this PR or a coordinated database change, or correct the names."),
    "unresolved-http": ("API endpoints not found", "Called by the Angular app but not defined in develop or this PR",
                        "Add the endpoints in this PR or a coordinated Web API change, or correct the URLs."),
    "unresolved-ef_column": ("EF column mappings not found", "Mapped to columns that are not defined in develop or this PR",
                             "Add the columns, or correct the mapping."),
    "unresolved-ef_table": ("Entities without a table", "No matching table or view in develop or this PR",
                            "Add the tables, or mark the entities as keyless if that is intended."),
    "unresolved-member": ("Members the graph could not resolve", "Referenced but not found by static analysis",
                          "Check each one; inherited framework members are a known false-alarm source."),
    "unresolved-template": ("Template reads a missing property", "Read in a template but not on the model",
                            "Add the property to the component, or correct the template."),
    "unresolved-tsread": ("Reads a missing property", "Read in code but not on the model",
                          "Add the property, or correct the reference."),
    "unresolved-api_field": ("Fields the API does not return", "Expected by the Angular model but not on the DTO",
                             "Add the fields to the DTO, or correct the Angular model."),
}


# Which layer's pull request an unresolved reference is waiting for.
_NEEDS = {"unresolved-http": "Web API", "unresolved-api_field": "Web API", "unresolved-sql_proc": "Database",
          "unresolved-sql_table": "Database", "unresolved-sql_column": "Database", "unresolved-ef_column": "Database",
          "unresolved-ef_table": "Database"}


def finding_marker(fingerprint: str) -> str:
    return f"<!-- prr:finding:{fingerprint} -->"


# Second marker on inline comments of AI findings, so a later run whose AI step failed never closes them as fixed.
AI_MARKER = "<!-- prr:source:ai -->"


def is_ai_item(item: dict) -> bool:
    return item.get("source") in ("AI review", "llm") or str(item.get("rule", "")).startswith("ai-")


# ── AI text is untrusted: it is shown on the pull request, so it must not inject markup ─────────────────────────

# Hosts AI text may link to; any other link is shown as plain code.
LINK_HOSTS = ("github.com", "dev.azure.com", "visualstudio.com", "learn.microsoft.com", "docs.microsoft.com",
              "owasp.org", "cwe.mitre.org", "developer.mozilla.org", "angular.dev", "angular.io")
_INTERNAL = re.compile(r"<!--\s*prr:[^>]*-->|prr:(?:summary|finding:[0-9a-fA-F]*|source:\w*)", re.I)
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]*)\)")
_LINK = re.compile(r"\[([^\]]*)\]\(([^)\s]*)(?:\s+\"[^\"]*\")?\)")
_BARE_URL = re.compile(r"(?<![`(])\b(?:https?|ftp)://[^\s<>()`]+", re.I)
_MENTION = re.compile(r"(?<![\w`/.])@(?=[A-Za-z0-9_<{\[])")


def _host_ok(url: str) -> bool:
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host == h or host.endswith("." + h) for h in LINK_HOSTS)


def _clean_prose(text: str) -> str:
    text = _IMAGE.sub(lambda m: f"(image: {m.group(1).strip() or 'no description'})", text)
    text = _LINK.sub(lambda m: m.group(0) if _host_ok(m.group(2)) else f"{m.group(1)} (`{m.group(2)}`)", text)
    text = _BARE_URL.sub(lambda m: m.group(0) if _host_ok(m.group(0)) else f"`{m.group(0)}`", text)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return _MENTION.sub("@\u200b", text)


def sanitize_ai(text: str) -> str:
    """Neutralise AI-written text before it is posted: our internal markers are stripped, raw HTML is escaped,
    images become plain text, links to hosts outside LINK_HOSTS are shown as code, and @mentions cannot notify."""
    if not text:
        return text or ""
    text = _INTERNAL.sub("", str(text))
    parts = re.split(r"(`[^`\n]*`)", text)   # code spans already render literally: leave their content alone
    return "".join(p if p.startswith("`") and p.endswith("`") and len(p) > 1 else _clean_prose(p) for p in parts)


def _clean_item(it: dict) -> dict:
    if not is_ai_item(it):
        return it
    out = {**it}
    for k in ("title", "problem", "impact", "resolution", "symbol"):
        if isinstance(out.get(k), str):
            out[k] = sanitize_ai(out[k])
    out["affected"] = [{**a, "name": sanitize_ai(a.get("name", ""))} if isinstance(a, dict) else a
                       for a in it.get("affected", [])]
    return out


# ── helpers ──────────────────────────────────────────────────────────────────

def _clip(text: str, limit: int) -> str:
    """Shorten at a sentence boundary when possible, else at a word boundary."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if out and len(out) + len(sentence) + 1 > limit:
            break
        out = f"{out} {sentence}".strip()
        if len(out) >= limit:
            break
    if len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "..."
    return out


def _base(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _where(loc: dict, link: bool = True) -> str:
    """File name and line. Linked only where it is worth the URL's length (about 270 characters each)."""
    if not loc.get("file"):
        return ""
    text = _base(loc["file"]) + (f":{loc['line']}" if loc.get("line") else "")
    return f"[`{text}`]({loc['url']})" if link and loc.get("url") else f"`{text}`"


_UNRESOLVED = re.compile(r"^Method (.+?) uses a member that does not exist: (.+)$")


def _short_title(title: str) -> str:
    m = _UNRESOLVED.match(title)
    return f"`{m.group(1)}` uses unresolved member `{m.group(2)}`" if m else _clip(title, 140)


def _ai(it: dict) -> str:
    return " · AI-suggested" if it.get("source") == "AI review" else ""


def _target(it: dict) -> str:
    return it["title"].rsplit(": ", 1)[-1].strip()


def _layer_name(role: str) -> str:
    return {"webapi": "Web API", "webapp": "Angular app", "database": "Database"}.get(role, role)


def _affects(items: list[dict]) -> str:
    """'Angular app (3 files), Web API (1 file)': distinct files per layer among the affected areas."""
    files: dict[str, set] = defaultdict(set)
    for it in items:
        for a in it.get("affected", []):
            if a.get("layer"):
                files[a["layer"]].add(a.get("file") or a.get("name") or "")
    return ", ".join(f"{k} ({len(v)} file{'' if len(v) == 1 else 's'})"
                     for k, v in sorted(files.items(), key=lambda kv: (-len(kv[1]), kv[0])))


# ── merging near-identical findings ──────────────────────────────────────────

def _places(items: list[dict], limit: int = 5) -> str:
    """The exact files and lines of the affected code: 'a.service.ts:74, b.ts:12 and 3 more'."""
    seen: list[str] = []
    for it in items:
        for a in it.get("affected", []):
            if a.get("file") and not a["file"].startswith("__"):
                t = f"`{_base(a['file'])}" + (f":{a['line']}" if a.get("line") else "") + "`"
                if a.get("url"):
                    t = f"[{t}]({a['url']})" if len(seen) < 2 else t
                if t not in seen:
                    seen.append(t)
    if not seen:
        return ""
    return ", ".join(seen[:limit]) + (f" and {len(seen) - limit} more" if len(seen) > limit else "")


def _entries(items: list[dict]) -> list[dict]:
    """One entry per finding, except that findings of a mergeable rule in the same file become one."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for it in items:
        key = (it.get("rule"), it["severity"], it["location"].get("file")) if it.get("rule") in _MERGE else (id(it),)
        groups[key].append(it)
    out = []
    for g in groups.values():
        first = g[0]
        if len(g) == 1 or first.get("rule") not in _MERGE:
            out.append({"items": g, "merged": False})
        else:
            out.append({"items": g, "merged": True})
    # An AI finding that names the same things as a merged graph finding is the same issue, restated.
    targets = {_target(i).lower() for e in out if e["merged"] for i in e["items"]}
    if targets:
        out = [e for e in out if e["merged"] or not (
            e["items"][0].get("source") == "AI review"
            and any(t in (e["items"][0]["title"] + " " + e["items"][0].get("problem", "")).lower() for t in targets))]
    order = {s: i for i, s in enumerate(_ORDER)}
    out.sort(key=lambda e: (order.get(e["items"][0]["severity"], 9), -len(e["items"])))
    return out


def _render_entry(n: int, e: dict) -> list[str]:
    items = e["items"]
    first = items[0]
    sev = SEVERITY.get(first["severity"], first["severity"])
    if e["merged"]:
        label, what, fix = _MERGE[first["rule"]]
        names = []
        for it in items:
            t = f"`{_target(it)}`"
            if t not in names:
                names.append(t)
        title = f"{label} ({len(names)})"
        problem = f"{what}: {', '.join(names[:6])}" + (f" and {len(names) - 6} more" if len(names) > 6 else "") + "."
        where = _where(first["location"])  # first occurrence; the others are on the same file
    else:
        title = _short_title(first["title"])
        problem = _clip(first.get("problem", ""), 320)
        fix = _clip(first.get("resolution", ""), 420)
        where = _where(first["location"])
    head = f"**{n}. {title}** · {sev}" + (f" · {where}" if where else "")
    lines = [head]
    if problem:
        lines += [f"> {problem}", ">"]
    if fix:
        lines += [f"> **Fix:** {fix}"]
    affects = _affects(items)
    if affects:
        lines += [">", f"> **Affects:** {affects}"]
        places = _places(items)
        if places:
            lines += [">", f"> **Where:** {places}"]
    return lines + [""]


# ── inline comment ───────────────────────────────────────────────────────────

def render_inline(item: dict) -> str:
    """Comment anchored to a code line: the location is implied, so only what matters is written."""
    ai = is_ai_item(item)
    item = _clean_item(item)
    lines = [finding_marker(item["fingerprint"]) + (f" {AI_MARKER}" if ai else ""),
             f"**{_short_title(item['title'])}** · {SEVERITY.get(item['severity'], item['severity'])} · {item['category']}", ""]
    if item.get("problem"):
        lines += [_clip(item["problem"], 340), ""]
    if item.get("impact"):
        lines += [f"**Impact:** {_clip(item['impact'], 220)}", ""]
    if item.get("resolution"):
        lines += [f"**Fix:** {_clip(item['resolution'], 340)}", ""]
    affects = _affects([item])
    if affects:
        lines += [f"**Affects:** {affects}", ""]
    places = _places([item])
    if places:
        lines += [f"**Where:** {places}", ""]
    return "\n".join(lines).rstrip() + "\n"


# ── verify section ───────────────────────────────────────────────────────────

def _verify_section(items: list[dict]) -> list[str]:
    lines = [f"### To verify ({len(items)})", ""]
    entries = _entries(items)
    if len(entries) <= MAX_VERIFY_LINES:
        for e in entries:
            first = e["items"][0]
            if e["merged"]:
                label = _MERGE[first["rule"]][0]
                lines.append(f"- **{SEVERITY.get(first['severity'])}:** {label} in {_where(first['location'], link=False)}: "
                             + ", ".join(f"`{_target(i)}`" for i in e["items"][:5]))
            else:
                lines.append(f"- **{SEVERITY.get(first['severity'])}{_ai(first)}:** {_short_title(first['title'])} "
                             f"({_where(first['location'], link=False)})")
                if first.get("impact"):
                    lines.append(f"  - Impact: {_clip(first['impact'], 260)}")
                if first.get("resolution"):
                    lines.append(f"  - Fix: {_clip(first['resolution'], 320)}")
                places = _places([first])
                if places:
                    lines.append(f"  - Where: {places}")
        return lines + [""]

    by_file: dict[tuple, list[dict]] = defaultdict(list)
    for it in items:
        by_file[(it["location"].get("file") or "(no file)", it["severity"])].append(it)
    order = {s: i for i, s in enumerate(_ORDER)}
    keys = sorted(by_file, key=lambda k: (order.get(k[1], 9), -len(by_file[k]), k[0]))
    lines += ["| Severity | File | What | Count |", "|---|---|---|--:|"]
    for k in keys[:10]:
        g = by_file[k]
        rules = {i.get("rule") for i in g}
        what = (_MERGE[next(iter(rules))][0] if len(rules) == 1 and next(iter(rules)) in _MERGE
                else (_short_title(g[0]["title"]) + _ai(g[0])) if len(g) == 1 else "Mixed findings")
        lines.append(f"| {SEVERITY.get(k[1], k[1])} | `{_base(k[0])}` | {what} | {len(g)} |")
    if len(keys) > 10:
        rest = sum(len(by_file[k]) for k in keys[10:])
        lines.append(f"| | {len(keys) - 10} more file(s) | | {rest} |")
    lines.append("")

    lines += [f"<details><summary>List all {len(items)}</summary>", ""]
    shown = 0
    for k in keys:
        lines.append(f"**{SEVERITY.get(k[1], k[1])} · `{_base(k[0])}`**")
        merged: dict[str, list[dict]] = {}
        for it in by_file[k]:
            m = _UNRESOLVED.match(it["title"])
            if m:
                merged.setdefault(m.group(1), []).append(it)
            else:
                lines.append(f"- {_short_title(it['title'])}" + (f" (line {it['location']['line']})" if it["location"].get("line") else ""))
                shown += 1
        for method, g in merged.items():
            lines.append(f"- `{method}` uses unresolved members: " + ", ".join(f"`{_UNRESOLVED.match(i['title']).group(2)}`" for i in g)
                         + (f" (line {g[0]['location']['line']})" if g[0]["location"].get("line") else ""))
            shown += len(g)
        lines.append("")
        if shown >= MAX_LISTED * 2:
            lines += ["The remaining items are in the web report.", ""]
            break
    return lines + ["</details>", ""]


def _files(n: int) -> str:
    return f"{n} file{'' if n == 1 else 's'}"


def _impact_line(r: dict) -> str:
    direct = r.get("direct", 0)
    rest = r["files"] - direct
    if direct and rest:
        count = f"{_files(direct)} {'uses' if direct == 1 else 'use'} it directly, {rest} more indirectly"
    elif direct:
        count = f"{_files(direct)} {'uses' if direct == 1 else 'use'} it directly"
    else:
        count = f"{_files(r['files'])} depend on it indirectly"
    return f"- {r['layer']}: {count}, e.g. " + ", ".join(f"`{x}`" for x in r["examples"][:3])


# ── summary comment ──────────────────────────────────────────────────────────

def render_markdown(doc: dict) -> str:
    doc = {**doc, "issues": [_clean_item(i) for i in doc["issues"]],
           "regressions": [_clean_item(i) for i in doc["regressions"]],
           "awaiting": [_clean_item(i) for i in doc.get("awaiting", [])],
           "summary": sanitize_ai(doc.get("summary", "")),
           "observations": [{**o, "title": sanitize_ai(o.get("title", "")), "problem": sanitize_ai(o.get("problem", ""))}
                            for o in doc.get("observations", [])]}
    risk, scope = doc["risk"], doc["scope"]
    issues, regressions = doc["issues"], doc["regressions"]
    branch = f" · `{scope['source_branch']}` → `{scope['target_branch']}`" if scope.get("source_branch") else ""

    fix_entries = _entries(issues)
    counts = []
    if issues:
        counts.append(f"**{len(fix_entries)} to fix**")
    if regressions:
        counts.append(f"**{len(regressions)} to verify**")
    awaiting = doc.get("awaiting", [])
    if awaiting:
        counts.append(f"**{len(awaiting)} waiting on companion PRs**")
    counts_line = " · ".join(counts) if counts else "**Nothing to fix or verify**"
    related = doc.get("related", [])
    related_line = ("**Reviewed together with:** " + ", ".join(
        (f"[{_layer_name(r['role'])} #{r['number']}]({r['url']})" if r.get("url")
         else f"{_layer_name(r['role'])} branch `{r.get('source_branch') or r.get('title', '')}`")
        for r in related)) if related else ""

    lines = [SUMMARY_MARKER, f"## Code Review: {doc['verdict']}", "",
             f"**Risk: {risk['level'].capitalize()} ({risk['score']}/100)** · {_files(len(scope['files']))}, "
             f"{scope['lines']:,} line{'' if scope['lines'] == 1 else 's'} · {scope['layer']}{branch}",
             counts_line] + ([related_line] if related_line else []) + ["", _clip(doc["summary"], 300), ""]

    if issues:
        lines += [f"### To fix ({len(fix_entries)})", ""]
        n = 0
        for e in fix_entries[:MAX_FIX_ENTRIES]:
            n += 1
            lines += _render_entry(n, e)
        rest = fix_entries[MAX_FIX_ENTRIES:]
        if rest:
            lines += [f"<details><summary>{len(rest)} more</summary>", ""]
            for e in rest:
                n += 1
                lines += _render_entry(n, e)
            lines += ["</details>", ""]

    if regressions:
        lines += _verify_section(regressions)

    deps = doc.get("dependencies", [])
    if deps:
        lines += ["### Merge order", ""]
        for d in deps:
            provides = ", ".join(f"`{x}`" for x in d["provides"][:5]) + (f" and {d['count'] - 5} more" if d["count"] > 5 else "")
            lines.append(f"- Merge **{_layer_name(d['role'])} {d.get('label') or '#' + str(d['number'])}** first: this PR uses {provides} from it.")
        lines.append("")
    if awaiting:
        lines += [f"### Waiting on companion changes ({len(awaiting)})", ""]
        for e in _entries(awaiting):
            first = e["items"][0]
            label = _MERGE[first["rule"]][0] if first.get("rule") in _MERGE else _short_title(first["title"])
            targets = ", ".join(f"`{_target(i)}`" for i in e["items"][:5])
            lines.append(f"- **{label}** in {_where(first['location'], link=False)}: {targets}")
        needed = sorted({_NEEDS[i["rule"]] for i in awaiting if i.get("rule") in _NEEDS})
        who = f"A {' and '.join(needed)} pull request is needed" if needed else "A companion pull request is needed"
        lines += ["", f"{who}. It is not in develop or in any related pull request yet. Once it is raised and linked to "
                      f"the same work item, this review updates.", ""]

    details = []
    if doc["observations"]:
        details += ["**Other observations**", ""] + [
            f"- {_clip(o['title'], 100)}: {_clip(o['problem'], 180)}" for o in doc["observations"][:5]] + [""]
    if doc["impact"]:
        details += ["**Impact: code outside this change that depends on it**", ""] + [_impact_line(r) for r in doc["impact"]] + [""]
    if risk["factors"]:
        details += ["**Risk score**", ""] + [f"- {f['name']}: {f['points']} ({_clip(f['detail'], 110)})" for f in risk["factors"]] + [""]
    baseline = ", ".join(f"{b['layer']} {b['commit']}" for b in doc["baseline"])
    if baseline:
        details += [f"**Reviewed against** latest {scope['target_branch']}: {baseline}", ""]
    if doc["notes"]:
        details += ["**Notes**", ""] + [f"- {n}" for n in doc["notes"]] + [""]
    if details:
        lines += ["<details><summary>Details</summary>", ""] + details + ["</details>", ""]
    lines.append("<sub>PR Reviewer: changes in this branch checked against a knowledge graph of the latest develop "
                 "(Angular app, Web API, database). Secret values are masked.</sub>")
    text = "\n".join(lines).rstrip() + "\n"
    if len(text) > MAX_CHARS:  # safety net: never post a comment the platform may reject
        text = text[:MAX_CHARS].rsplit("\n", 1)[0]
        text += "\n" + "</details>\n" * max(0, text.count("<details") - text.count("</details>"))
        text += "\n_Comment shortened. The full review is in the web report._\n"
    return text
