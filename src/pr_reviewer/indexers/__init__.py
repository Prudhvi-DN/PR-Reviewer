from __future__ import annotations

from ..config import DATABASE, WEBAPI, WEBAPP
from ..graph.model import FileFacts
from .angular import index_angular
from .base import wants_file
from .csharp import index_csharp
from .sql import index_sql


def index_file(role: str, path: str, source: str) -> FileFacts:
    source = source.lstrip("\ufeff")  # SSDT / Visual Studio files often start with a UTF-8 BOM
    if role == WEBAPP:
        return index_angular(path, source)
    if role == WEBAPI:
        return index_csharp(path, source)
    if role == DATABASE:
        return index_sql(path, source)
    raise ValueError(f"unknown repo role {role}")


__all__ = ["index_file", "wants_file"]
