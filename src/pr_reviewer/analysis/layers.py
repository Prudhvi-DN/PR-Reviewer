"""The layers a request travels through, top to bottom: the structure every dependency view is drawn in.

    Screens → Client services → API endpoints → Business logic → Procedures & views → Tables & columns

The Developers map places whole units (a component, a controller, a procedure) in these layers; the Code graph places
single symbols (a method, an endpoint, a column). Both use the same six layers, so a unit and its members always sit
in the same column. A link pointing "down" the layers is the normal direction of use (a screen calls an API, a
procedure reads a table); following links back "up" gives what breaks when something changes.
"""
from __future__ import annotations

import posixpath
import re

from ..graph.model import Node

LAYERS: list[dict] = [
    {"id": "screen", "title": "Screens", "sub": "Angular components"},
    {"id": "client", "title": "Client services", "sub": "TypeScript services & models"},
    {"id": "api", "title": "API endpoints", "sub": "ASP.NET controllers"},
    {"id": "logic", "title": "Business logic", "sub": "Services & data access"},
    {"id": "sql", "title": "Procedures & views", "sub": "SQL Server"},
    {"id": "table", "title": "Tables & columns", "sub": "SQL Server schema"},
]
LAYER_IDS = [x["id"] for x in LAYERS]

_SCREEN_FILE = re.compile(r"\.(component|page)\.(ts|html)$|\.html$", re.IGNORECASE)
_DB_SCHEMA_KINDS = {"db_table", "db_column", "db_type", "db_type_column"}


def node_layer(n: Node) -> str:
    """Layer of a single symbol (Code graph)."""
    if n.repo in ("database", "devdb"):
        return "table" if n.kind in _DB_SCHEMA_KINDS else "sql"
    if n.repo == "webapp":
        if n.kind == "ng_template" or (n.kind != "http_call" and _SCREEN_FILE.search(n.file or "")):
            return "screen"
        return "client"
    if n.repo == "webapi":
        if n.kind == "api_endpoint" or posixpath.basename(n.file or "").lower().endswith("controller.cs"):
            return "api"
        return "logic"
    return "logic"


def unit_layer(kind_label: str, repo: str) -> str:
    """Layer of a whole unit (Developers map), from its plain kind (see feature_map.kind_label)."""
    k = kind_label.lower()
    if k == "screen":
        return "screen"
    if k in ("app service", "app code"):
        return "client"
    if k == "api":
        return "api"
    if k == "table" or k.endswith(" table"):
        return "table"
    if repo in ("database", "devdb"):
        return "sql"
    if repo == "webapp":
        return "client"
    return "logic"


def layers_used(ids) -> list[dict]:
    """The layers present, in order."""
    used = set(ids)
    return [x for x in LAYERS if x["id"] in used]
