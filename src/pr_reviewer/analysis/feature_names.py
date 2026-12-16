"""Product-friendly names for the boxes of the feature map.

The graph decides which boxes exist and how they link; this only gives each one a plain name a product person would
use, and says whether it is shared plumbing (sign-in, notifications, logging, generic widgets) rather than part of the
feature. The AI sees names, file paths, endpoints and neighbour names, never source code. Answers are saved, keyed by
box and a fingerprint of what the box is, so a name is written once and stays the same until the code changes. A name
edited by a person is kept over the AI's and is never overwritten.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Optional

from ..config import Settings

BATCH = 40
PROMPT_VERSION = "2"   # bump when the naming prompt changes, so saved AI names are written again (edited names are kept)
MAX_NAME = 60

SYSTEM_PROMPT = """You name parts of a software product for product managers who know the product but not the code.
You get a list of items from the code (screens, APIs, database tables). For each, give:
- "name": 2 to 5 words a product person would use for this part of the product, in sentence case, no code words
  (no Component, Controller, Service, Dto, Repository, Id, underscores or camelCase). A screen is named by what a user
  does or sees ("Create a scenario"), an API by the capability it offers ("Scenario management"), a table by what it
  holds ("Scenario results"). A report dataset (a stored procedure or function whose name or path says Report, Dataset,
  Reporting or DWH) is named by the report it feeds ("Allocation report", "Capability report"). A procedure that writes
  data in from outside (names with ApiWrite, Import, Upload, Sync) is named by what it brings in ("Field values API
  import"). A script or function is named by its job. Keep acronyms uppercase and as written (ACFD, DWH, KPI); never
  expand an acronym you cannot see defined, and never leave a lowercase fragment like "Acfd". Only use what the name, file path, endpoints, columns and neighbours support. Never invent
  features. If you cannot tell, reword the technical name in plain words.
- "shared": true only when the item serves the whole application rather than one feature: sign-in and permissions,
  notifications, logging and auditing, generic UI building blocks (tables, dialogs, pickers, loaders, filters), plain
  utilities. Otherwise false.
Return JSON only: {"items": [{"id": "<id as given>", "name": "...", "shared": false}]} with one entry per item."""

_CODE_WORDS = re.compile(r"\b(Component|Controller|Dto|Repository)\b")


def _clean(name: object) -> str:
    s = re.sub(r"\s+", " ", str(name or "")).strip().strip("\"'`.")
    s = re.sub(r"[<>{}\[\]\\|]", "", s)
    return s[:MAX_NAME].strip()


def fingerprint(box: dict) -> str:
    raw = "|".join([PROMPT_VERSION, box.get("technical", ""), box.get("file", ""), ",".join(box.get("parts", [])[:8])])
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


class NameStore:
    """names.json next to the graph cache: {box id: {name, shared, fp, source: "ai"|"edited"}}."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock = threading.Lock()
        self.data: dict[str, dict] = {}
        try:
            d = json.loads(self.path.read_text())
            if isinstance(d, dict):
                self.data = {k: v for k, v in d.items() if isinstance(v, dict) and v.get("name")}
        except Exception:
            pass

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)

    def get(self, box: dict) -> Optional[dict]:
        e = self.data.get(box["id"])
        if e and (e.get("source") == "edited" or e.get("fp") == fingerprint(box)):
            return e
        return None

    def put_ai(self, box: dict, name: str, shared: bool) -> None:
        with self.lock:
            if self.data.get(box["id"], {}).get("source") == "edited":
                return
            self.data[box["id"]] = {"name": name, "shared": shared, "fp": fingerprint(box), "source": "ai"}
            self._save()

    def put_edit(self, box_id: str, name: str, shared: Optional[bool] = None) -> dict:
        name = _clean(name)
        with self.lock:
            old = self.data.get(box_id, {})
            if not name:   # an empty name takes the edit back: the AI will name it again
                self.data.pop(box_id, None)
                self._save()
                return {}
            e = {"name": name, "shared": old.get("shared", False) if shared is None else shared, "fp": old.get("fp", ""),
                 "source": "edited"}
            self.data[box_id] = e
            self._save()
            return e


def _ask(settings: Settings, items: list[dict]) -> dict[str, dict]:
    from openai import OpenAI

    client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url or None)
    request = dict(model=settings.openai_model, response_format={"type": "json_object"},
                   messages=[{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": json.dumps({"items": items}, ensure_ascii=False)}])
    try:
        resp = client.chat.completions.create(**request, temperature=0, seed=7)
    except Exception as exc:
        if getattr(exc, "status_code", None) != 400 or not re.search(r"temperature|seed", str(exc), re.I):
            raise
        resp = client.chat.completions.create(**request)
    data = json.loads(resp.choices[0].message.content or "{}")
    out: dict[str, dict] = {}
    for it in (data.get("items") if isinstance(data, dict) else None) or []:
        if isinstance(it, dict) and it.get("id") and _clean(it.get("name")):
            out[str(it["id"])] = {"name": _clean(it["name"]), "shared": it.get("shared") is True}
    return out


def name_boxes(settings: Settings, store: NameStore, boxes: list[dict]) -> tuple[dict[str, dict], str]:
    """Names for `boxes` (dicts with id, technical, kind, file, parts, neighbours). Returns ({id: {name, shared, source}},
    note). Boxes the AI could not name are missing from the result, and `note` says why."""
    result: dict[str, dict] = {}
    todo: list[dict] = []
    for b in boxes:
        e = store.get(b)
        if e:
            result[b["id"]] = {"name": e["name"], "shared": bool(e.get("shared")), "source": e.get("source", "ai")}
        else:
            todo.append(b)
    if not todo:
        return result, ""
    if not settings.openai_api_key or not settings.openai_model:
        return result, "Names are not AI-written: set OPENAI_API_KEY and PRR_OPENAI_MODEL."
    note = ""
    for i in range(0, len(todo), BATCH):
        chunk = todo[i:i + BATCH]
        ask = [{"id": b["id"], "kind": b["kind"], "technical_name": b["technical"], "file": b["file"],
                "parts": b.get("parts", [])[:8], "linked_to": b.get("neighbours", [])[:6]} for b in chunk]
        try:
            got = _ask(settings, ask)
        except Exception as exc:
            note = f"Names are not AI-written this time ({type(exc).__name__}); showing plain code names."
            break
        for b in chunk:
            g = got.get(b["id"])
            if g and not _CODE_WORDS.search(g["name"]):
                store.put_ai(b, g["name"], g["shared"])
                result[b["id"]] = {**g, "source": "ai"}
    return result, note
