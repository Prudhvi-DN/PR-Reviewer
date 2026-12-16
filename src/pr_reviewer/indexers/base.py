"""Shared helpers for the tree-sitter based indexers."""
from __future__ import annotations

import hashlib
import re
from functools import lru_cache
from typing import Iterator, Optional

from tree_sitter import Language, Node as TSNode, Parser

from ..config import DATABASE, WEBAPI, WEBAPP

_SKIP_DIRS = re.compile(
    r"(^|/)(node_modules|dist|\.angular|bin|obj|\.git|\.vs|\.vscode|coverage|wwwroot/lib)(/|$)",
    re.IGNORECASE,
)
# NuGet's restore folder; in an Angular workspace `packages/` holds real source (monorepo libraries).
_NUGET_DIR = re.compile(r"(^|/)packages(/|$)", re.IGNORECASE)


def wants_file(role: str, path: str) -> bool:
    """Which files each indexer cares about."""
    if _SKIP_DIRS.search(path) or (role != WEBAPP and _NUGET_DIR.search(path)):
        return False
    p = path.lower()
    if role == WEBAPP:
        return (p.endswith(".ts") and not p.endswith(".d.ts")) or p.endswith(".html")
    if role == WEBAPI:
        # EF designer/snapshot files are generated noise.
        return p.endswith(".cs") and not p.endswith((".designer.cs", "modelsnapshot.cs", ".g.cs"))
    if role == DATABASE:
        return p.endswith(".sql")
    return False


def is_test_path(path: str) -> bool:
    p = path.lower()
    if re.search(r"(\.spec\.ts$|\.test\.ts$|(^|/)tests?/|\.tests?/|e2e/)", p):
        return True
    # OrderServiceTests.cs / OrderTest.cs, but not GetLatest.cs or Contest.cs: "Test" must start a word (PascalCase).
    return bool(re.search(r"(^|/|[a-z0-9])Tests?\.cs$", path))


@lru_cache(maxsize=None)
def ts_parser(lang: str) -> Parser:
    if lang == "csharp":
        import tree_sitter_c_sharp as m

        return Parser(Language(m.language()))
    import tree_sitter_typescript as m

    return Parser(Language(m.language_typescript()))


def text(node: Optional[TSNode]) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def line(node: TSNode) -> int:
    return node.start_point[0] + 1


def end_line(node: TSNode) -> int:
    return node.end_point[0] + 1


def walk(node: TSNode, types: Optional[set[str]] = None, stop: Optional[set[str]] = None) -> Iterator[TSNode]:
    """Depth-first over named descendants; doesn't descend into `stop` types."""
    stack = list(reversed(node.named_children))
    while stack:
        n = stack.pop()
        if types is None or n.type in types:
            yield n
        if stop and n.type in stop:
            continue
        stack.extend(reversed(n.named_children))


def sig_hash(*parts: object) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def body_hash(node: Optional[TSNode]) -> str:
    """Whitespace-insensitive hash of a node's source, so reformatting isn't a change."""
    if node is None:
        return ""
    return sig_hash(re.sub(r"\s+", " ", text(node)).strip())


def camel(name: str) -> str:
    return name[:1].lower() + name[1:] if name else name


# Generic wrappers that don't change the payload shape seen by a client.
_WRAPPERS = {
    "task", "valuetask", "actionresult", "iactionresult", "observable", "promise",
    "ienumerable", "icollection", "ilist", "list", "ireadonlylist", "ireadonlycollection",
    "array", "readonlyarray", "iqueryable", "pagedresult", "httpresponse", "results",
    "ok", "nullable",
}
_COLLECTIONS = {"ienumerable", "icollection", "ilist", "list", "ireadonlylist", "ireadonlycollection", "array", "readonlyarray", "iqueryable"}


def unwrap_type(type_text: str) -> tuple[str, bool]:
    """'Task<ActionResult<List<OrderDto>>>' → ('OrderDto', True). Returns (core, is_collection)."""
    t = re.sub(r"\s+", "", type_text or "").replace("global::", "")  # C# `global::Ns.Type`
    is_coll = False
    while True:
        t = t.rstrip("?").replace("|null", "").replace("|undefined", "")
        if t.endswith("[]"):
            t, is_coll = t[:-2], True
            continue
        m = re.match(r"^([\w.]+)<(.+)>$", t)
        if m and m.group(1).split(".")[-1].lower() in _WRAPPERS:
            if m.group(1).split(".")[-1].lower() in _COLLECTIONS:
                is_coll = True
            t = m.group(2)
            continue
        break
    return t.split(".")[-1] if re.match(r"^[\w.]+$", t) else t, is_coll
