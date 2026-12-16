"""Change assessment for product teams: what a described change to a feature could affect.

The knowledge graph decides which features are connected and how; the AI only judges, from the team's own description,
which of those connections the change would actually reach. It sees plain product names (never source code) and may
only refer to the features it was given, so it cannot invent areas. Without an AI key a plain assessment is built from
the graph alone (how tightly each feature is connected), and says so.
"""
from __future__ import annotations

import json
import re

from ..config import Settings
from .secrets import redact

MAX_DESC = 2000
RISKS = ("high", "medium", "low", "none")
_IMPACT_RISK = {"likely": "high", "check": "medium", "none": "none"}

SYSTEM_PROMPT = """You help a product team answer one question before they write a PBI: will this planned change break or
affect any OTHER feature? You get the feature being changed (with the parts it is made of), what it is built on, the other
features connected to it, and the team's own description of the change. Each connected feature says how it is connected:
"uses it directly", "shares" something it is built on (the shared items are named), "depends on it indirectly", "is relied
on by it" (the changed feature depends on that one), or "reads or writes the same data" (a report, import or integration
with no screen of its own). Names are plain product names taken from the code.

Decide, for EVERY connected feature, whether this specific change reaches it:
- "likely": reserve this for a feature whose own name says it handles the very thing being changed (for example a screen
  that edits fields when the limit on fields changes), or one that the description itself names. Being connected, or
  sharing data with the changed feature, is NOT enough for "likely".
- "check": it shares data or logic with the changed feature and could be reached, but nothing in its name shows it is
  sensitive to this change. This is the right answer whenever you cannot tell from names alone. "check" must say exactly
  what to look for (for example whether it lists every field as a column, caps the number of fields, or validates the
  count).
- "none": the change cannot reach it. Say why, in one sentence. Saying so explicitly is as useful as naming the risks.
Judge the CHANGE, not the connection: being connected is not the same as being affected. A change to a number of fields
reaches things that count, list, validate or export fields; it does not reach things that only read one record.

Rules:
- Refer to connected features only by the exact id given, and cover every one of them. Never invent features or screens.
- "why": one plain sentence tying the described change to that feature. "check": REQUIRED for likely and check: one concrete thing to confirm, written as an action the team can do; "" only for none.
- "summary": two sentences at most, plain language: what the change does and whether it stays inside this feature. Never
  mention what you were or were not given or provided ("no connected features were provided"); just say what is true.
- "inside": parts of the changed feature itself that must honour the change. Use exact names from "built_on" or the
  feature's own name; give "why" and "check". Give this even when nothing else is affected.
- "questions": up to three things the team must decide before building, about the change itself.
- Plain, professional language for product managers. No code, no technical words (API, table, endpoint, component,
  database, service), no emojis.
Return JSON only: {"summary": "...", "affected": [{"id": "...", "impact": "likely|check|none", "why": "...", "check": "..."}],
"inside": [{"name": "...", "why": "...", "check": "..."}], "questions": ["..."]}"""

_REL_TEXT = {"direct": "uses it directly", "shared": "shares parts with it", "indirect": "depends on it indirectly",
             "relied": "is relied on by it", "data": "reads or writes the same data (a report, import or integration)",
             "mutual": "depends on it and it depends on that feature (they depend on each other)"}


def context(impact: dict, description: str) -> dict:
    names = {x["id"]: x["label"] for x in impact["starts"] + impact["foundations"] + impact["features"] + impact.get("items", [])}
    return {
        "change_description": redact(description)[:MAX_DESC],
        "feature_being_changed": [{"name": s["label"], "what_it_is": s.get("summary", ""), "made_of": s["parts"][:8]} for s in impact["starts"]],
        "built_on": [f["label"] for f in impact["foundations"]],
        "connected_features": [{"id": f["id"], "name": f["label"], "what_it_is": f.get("summary", ""), "connection": _REL_TEXT[f["relation"]],
                                "shared_items": [names.get(v, "") for v in f["via"] if names.get(v)][:6],
                                "through": names.get(f.get("via_feature") or "", "")} for f in impact["features"]],
    }


def baseline(impact: dict) -> dict:
    """What the graph alone says: how tightly each feature is connected. No judgement about the change."""
    names = {x["id"]: x["label"] for x in impact["starts"] + impact["foundations"] + impact["features"] + impact.get("items", [])}
    affected = []
    for f in impact["features"]:
        shared = ", ".join(names[v] for v in f["via"][:3] if v in names)
        why = {"direct": "Uses this feature directly.", "data": f"Reads or writes {shared or 'the same data'}, as a report, import or integration.",
               "mutual": f"They depend on each other{f' through {shared}' if shared else ''}, so a change on either side can reach the other.", "indirect": f"Uses {names.get(f.get('via_feature') or '', 'a connected feature')}, which uses this feature.",
               "relied": "This feature relies on it, so a change to it can break this feature."}.get(
            f["relation"], f"Shares {shared} with this feature." if shared else "Shares parts with this feature.")
        affected.append({"id": f["id"], "risk": f["level"], "why": why, "check": f"Confirm {f['label']} still works as before."})
    return {"summary": "", "affected": affected, "inside": [], "questions": [], "verdict": "unknown", "headline": ""}


def headline(verdict: str, affected: list[dict], names: dict[str, str], total: int) -> str:
    """The answer to 'does this change affect other features?', worded from the verdict itself so it never disagrees with
    the list below it."""
    hit = [a for a in affected if a["risk"] == "high"]
    maybe = [a for a in affected if a["risk"] == "medium"]
    nm = lambda xs: ", ".join(names.get(a["id"], "") for a in xs[:3] if names.get(a["id"])) + (f" and {len(xs) - 3} more" if len(xs) > 3 else "")
    if verdict == "yes":
        return f"Yes: {len(hit)} other feature{'s' if len(hit) != 1 else ''} {'are' if len(hit) != 1 else 'is'} likely affected ({nm(hit)})."
    if verdict == "possibly":
        return f"Possibly: {len(maybe)} other feature{'s' if len(maybe) != 1 else ''} could be affected, depending on how {'they work' if len(maybe) != 1 else 'it works'} ({nm(maybe)})."
    if total:
        return f"No: none of the {total} connected feature{'s' if total != 1 else ''} should be affected by this change."
    return "No: no other feature depends on this one, so this change should stay inside it."


def _ask(settings: Settings, ctx: dict) -> dict:
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url or None)
    request = dict(model=settings.openai_model, response_format={"type": "json_object"},
                   messages=[{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": json.dumps(ctx, ensure_ascii=False)}])
    try:
        resp = client.chat.completions.create(**request, temperature=0.2)
    except Exception as exc:
        if getattr(exc, "status_code", None) != 400 or not re.search(r"temperature", str(exc), re.I):
            raise
        resp = client.chat.completions.create(**request)
    data = json.loads(resp.choices[0].message.content or "{}")
    return data if isinstance(data, dict) else {}


def _text(v: object, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:limit]


def assess(settings: Settings, impact: dict, description: str) -> tuple[dict, str]:
    """(assessment, note). `assessment` = {ai, summary, affected: [{id, risk, why, check}], questions}.
    Falls back to the graph-only assessment, with a note, when the AI is unavailable."""
    base = baseline(impact)
    if not settings.openai_api_key or not settings.openai_model:
        return {**base, "ai": False}, "AI is not configured, so this shows how tightly each feature is connected. Set OPENAI_API_KEY and PRR_OPENAI_MODEL."
    ids = {f["id"] for f in impact["features"]}
    try:
        got = _ask(settings, context(impact, description))
    except Exception as exc:
        return {**base, "ai": False}, f"The AI could not be used this time ({type(exc).__name__}); showing how tightly each feature is connected."
    affected, seen = [], set()
    for it in got.get("affected") or []:
        if not isinstance(it, dict) or str(it.get("id")) not in ids or str(it["id"]) in seen:
            continue
        seen.add(str(it["id"]))
        raw = str(it.get("impact") or it.get("risk") or "").lower()
        risk = _IMPACT_RISK.get(raw, raw if raw in RISKS else "medium")
        label = next((f["label"] for f in impact["features"] if f["id"] == str(it["id"])), "this feature")
        chk = _text(it.get("check")) or f"Confirm {label} still works as before with the changed value."
        affected.append({"id": str(it["id"]), "risk": risk, "why": _text(it.get("why")), "check": chk if risk != "none" else ""})
    for f in impact["features"]:    # a feature the model skipped is not claimed to be unaffected: it is marked for checking
        if f["id"] not in seen:
            affected.append({"id": f["id"], "risk": "medium", "why": "Not assessed; connected to the changed feature.", "check": f"Confirm {f['label']} still works as before."})
    allowed = {x["label"].lower(): x["label"] for x in impact["starts"] + impact["foundations"]}
    inside, seen_in = [], set()
    for it in got.get("inside") or []:
        canon = allowed.get(_text(it.get("name") if isinstance(it, dict) else "", 80).lower())
        if canon and canon not in seen_in:
            seen_in.add(canon)
            inside.append({"name": canon, "why": _text(it.get("why")), "check": _text(it.get("check"))})
    order = {r: i for i, r in enumerate(RISKS)}
    affected.sort(key=lambda a: order[a["risk"]])
    questions = [_text(q, 240) for q in (got.get("questions") or []) if _text(q)][:3]
    verdict = "yes" if any(a["risk"] == "high" for a in affected) else "possibly" if any(a["risk"] == "medium" for a in affected) else "no"
    names = {f["id"]: f["label"] for f in impact["features"]}
    head = headline(verdict, affected, names, len(impact["features"]))
    return {"ai": True, "verdict": verdict, "headline": head, "summary": _text(got.get("summary"), 600), "affected": affected,
            "inside": inside[:8], "questions": questions}, ""
