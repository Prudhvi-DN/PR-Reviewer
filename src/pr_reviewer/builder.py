"""Baseline sync, indexing and graph construction.

`sync_baseline` fetches the latest base branch of every repo and then calls
`index_baseline`, which keeps the fact cache in sync with it (incrementally, by
blob sha) plus the dev DB structure. Reviews always run after a sync, so they
never compare against stale code.
`build_graph` assembles a linked KnowledgeGraph from cached facts, optionally
overlaid with a PR's changed files, so the baseline and "develop + this PR"
graphs are produced by the same code path.
"""
from __future__ import annotations

import base64
import copy
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from .config import DATABASE, DEVDB, WEBAPI, WEBAPP, Settings
from .gitio import WORKTREE, GitError, GitRepo, MissingBranchError
from .graph.model import FileFacts, KnowledgeGraph
from .graph.store import FactStore
from .indexers import index_file, wants_file
from .indexers.sql import DEVDB_PATH, build_schema, canonical_type, devdb_facts, schema_facts
from .linkers import link_graph

Log = Callable[[str], None]


def natural_key(path: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", path)]


@dataclass
class IndexReport:
    repos: dict[str, dict] = field(default_factory=dict)
    devdb: Optional[str] = None
    errors: list[str] = field(default_factory=list)
    fetched: dict[str, str] = field(default_factory=dict)   # role → fetched base commit
    offline: bool = False
    missing: dict[str, str] = field(default_factory=dict)   # role → why it has no baseline for this branch


class SyncError(RuntimeError):
    pass


def auth_header_for(settings: Settings, remote: str) -> Optional[str]:
    """HTTP auth header for fetching from `remote`, built from the configured tokens."""
    def basic(user: str, secret: str) -> str:
        return "Authorization: Basic " + base64.b64encode(f"{user}:{secret}".encode()).decode()

    is_azure = "dev.azure.com" in remote or "visualstudio.com" in remote
    if settings.git_fetch_token:
        return basic("x-access-token" if not is_azure else "", settings.git_fetch_token)
    if is_azure:
        if settings.system_access_token:
            return f"Authorization: Bearer {settings.system_access_token}"
        if settings.azure_devops_token:
            return basic("", settings.azure_devops_token)
    elif "github" in remote and settings.github_token:
        return basic("x-access-token", settings.github_token)
    return None


Progress = Callable[[str, str, dict], None]  # (step, "running"|"done"|"failed"|"skipped", detail)


def _noop(*_) -> None:
    pass


def sync_baseline(settings: Settings, offline: Optional[bool] = None, log: Log = lambda _: None,
                  progress: Progress = _noop, require: Optional[str] = None) -> IndexReport:
    """Fetch the latest base branch of every configured repo, then refresh the graph.

    Raises SyncError if any repo can't be fetched (unless offline), so a review never
    silently runs against an old develop. A repo whose remote simply has no such branch (a release branch that only
    exists in some repos) is not an error: it is left out of the baseline and listed in `missing`, unless it is
    `require` (the repo of the pull request under review, which must have its own target branch).
    """
    offline = settings.offline if offline is None else offline
    fetched: dict[str, str] = {}
    failures: list[str] = []
    missing: dict[str, str] = {}
    branch = settings.base_branch
    if not offline and settings.base_ref != WORKTREE:
        progress("fetch", "running", {})
        detail: dict = {}
        for role in settings.configured_roles():
            repo = repo_for(settings, role)
            if repo is None or not repo.is_repo():
                failures.append(f"{role}: {settings.repo_path(role)} is not a git repository")
                continue
            before = repo.rev_parse(f"refs/remotes/origin/{branch}") if repo.ref_exists(f"refs/remotes/origin/{branch}") else ""
            try:
                commit = repo.fetch_branch(branch, auth_header_for(settings, repo.remote_url()))
                fetched[role] = commit
                new = repo.commits_between(before, commit) if before else 0
                detail[role] = {"commit": commit[:10], "new_commits": new}
                log(f"{role}: fetched origin/{branch} @ {commit[:10]}" + (f" (+{new} new commits)" if new else ""))
            except MissingBranchError as exc:
                if role == require:
                    failures.append(f"{role}: {exc}")
                else:
                    missing[role] = f"the {role} repository has no '{branch}' branch"
                    detail[role] = {"missing": True}
                    log(f"{role}: no origin/{branch}; left out of the baseline")
            except GitError as exc:
                failures.append(f"{role}: {exc}")
        if failures:
            progress("fetch", "failed", {"errors": failures})
            raise SyncError("Could not fetch the latest base branch, so the review would not be reliable:\n  "
                            + "\n  ".join(failures)
                            + "\nFix access (token / credentials) or re-run with --offline to use the local refs.")
        progress("fetch", "done", detail)
    else:
        log("offline: using local refs without fetching (results may be stale)")
        progress("fetch", "skipped", {"reason": "offline — local refs used, may be stale"})
    progress("index", "running", {})
    report = index_baseline(settings, log=log, skip=missing)
    report.fetched, report.offline = fetched, offline
    if require and require in report.missing:
        progress("index", "failed", {"errors": [report.missing[require]]})
        raise SyncError(f"No baseline for the pull request's own repository: {report.missing[require]}.")
    if report.errors and not report.repos:
        progress("index", "failed", {"errors": report.errors})
        raise SyncError("Indexing failed:\n  " + "\n  ".join(report.errors))
    progress("index", "done", {"repos": report.repos, "devdb": report.devdb, "errors": report.errors[:10]})
    return report


def repo_for(settings: Settings, role: str) -> Optional[GitRepo]:
    path = settings.repo_path(role)
    return GitRepo(path) if path else None


def base_ref_for(settings: Settings, repo: GitRepo) -> str:
    if settings.base_ref == WORKTREE or not repo.is_repo():
        return WORKTREE
    return repo.resolve_base_ref(settings.base_ref, settings.base_branch)


def _drop_role(store: FactStore, role: str) -> None:
    """Forget a role's baseline (its branch is gone): no stale facts from an earlier index may stand in for it."""
    store.delete(role, set(store.shas(role)))
    store.set_json(f"base:{role}", {})


def index_baseline(settings: Settings, roles: Optional[Iterable[str]] = None, with_devdb: bool = True,
                   log: Log = lambda _: None, skip: Optional[dict[str, str]] = None) -> IndexReport:
    report = IndexReport()
    report.missing = dict(skip or {})
    settings.graph_path.parent.mkdir(parents=True, exist_ok=True)
    store = FactStore(settings.graph_path)
    try:
        for role in roles or settings.configured_roles():
            repo = repo_for(settings, role)
            if repo is None or not repo.path.exists():
                report.errors.append(f"{role}: path not configured or missing ({settings.repo_path(role)})")
                continue
            if role in report.missing:
                _drop_role(store, role)
                continue
            try:
                ref = base_ref_for(settings, repo)
            except GitError:
                # Offline (or never fetched) and no local ref for this branch: the repo has no baseline for it.
                report.missing[role] = f"the {role} repository has no '{settings.base_branch}' branch"
                _drop_role(store, role)
                log(f"{role}: no {settings.base_branch} ref; left out of the baseline")
                continue
            entries = [e for e in repo.list_files(ref) if wants_file(role, e.path)]
            cached = store.shas(role)
            stale = [e for e in entries if cached.get(e.path) != e.sha]
            removed = set(cached) - {e.path for e in entries}
            if ref == WORKTREE:
                contents = {e.sha: repo.read_file(WORKTREE, e.path) or "" for e in stale}
            else:
                contents = repo.read_blobs(e.sha for e in stale)
            for e in stale:
                try:
                    store.put(e.sha, index_file(role, e.path, contents.get(e.sha, "")))
                except Exception as exc:  # one unparsable file must not stop the index
                    report.errors.append(f"{role}:{e.path}: {exc}")
            store.delete(role, removed)
            commit = repo.rev_parse(ref)
            store.set_json(f"base:{role}", {"ref": ref, "commit": commit, "path": str(repo.path),
                                            "indexed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")})
            report.repos[role] = {"ref": ref, "commit": commit[:12], "files": len(entries),
                                  "parsed": len(stale), "removed": len(removed)}
            log(f"{role}: {len(entries)} files @ {ref} ({len(stale)} parsed, {len(removed)} removed)")
        if with_devdb and settings.dev_db_connection:
            try:
                from .indexers.db_schema import introspect

                ops = introspect(settings.dev_db_connection)
                store.put("devdb", devdb_facts(ops))
                report.devdb = f"{sum(1 for o in ops if o['op'] == 'create_table')} tables, " \
                               f"{sum(1 for o in ops if o['op'] == 'module')} modules"
                log(f"devdb: {report.devdb}")
            except Exception as exc:
                report.errors.append(f"devdb: {exc}")
        store.set_json("missing", report.missing)
        store.set_json("branch", {"name": settings.base_branch})
        store.commit()
    finally:
        store.close()
    return report


@dataclass
class GraphBundle:
    graph: KnowledgeGraph
    schema: dict
    facts: dict[tuple[str, str], FileFacts]
    sql_layout: str = "path"


def load_facts(settings: Settings) -> dict[tuple[str, str], FileFacts]:
    store = FactStore(settings.graph_path)
    try:
        return {(f.repo, f.path): f for f in store.load()}
    finally:
        store.close()


# Folders that hold one object definition per file in an SSDT / state-based database project.
_SSDT_DEFINITION_DIRS = {"tables", "views", "stored procedures", "storedprocedures", "procedures", "procs", "functions",
                         "user defined types", "types", "synonyms", "sequences", "schemas"}
_MIGRATION_VERSION = [re.compile(r"^[Vv](\d+(?:[._]\d+)*)__"), re.compile(r"^(\d{3,14})(?=[_\-. ])")]



def detect_sql_layout(facts: dict[tuple[str, str], FileFacts]) -> str:
    """Which layout the database repo uses: "ssdt" when most SQL files (20 or more) sit in object folders (Tables/,
    Stored Procedures/ ...) and versioned scripts are the minority, "migrations" when most carry a version prefix (V1__x.sql, 0042_x.sql), otherwise "path"."""
    paths = [f.path for f in facts.values() if f.repo == DATABASE and f.path.lower().endswith(".sql") and not f.path.startswith("__")]
    if len(paths) < 3:
        return "path"
    in_defs = sum(1 for p in paths if {s.lower() for s in p.split("/")[:-1]} & _SSDT_DEFINITION_DIRS)
    versioned = sum(1 for p in paths if any(rx.match(p.rsplit("/", 1)[-1]) for rx in _MIGRATION_VERSION))
    if in_defs >= 20 and in_defs * 2 >= len(paths) and in_defs >= 2 * versioned:   # a real SSDT project, not a handful
        return "ssdt"
    if versioned * 2 >= len(paths):
        return "migrations"
    return "path"


def sql_sort_key(path: str, layout: str = "path") -> tuple:
    """Order in which SQL files are replayed into the schema.

    path        plain path order (default; the previous behaviour)
    ssdt        object-definition folders (Tables/, Views/, Stored Procedures/…) last, so they are the truth and
                one-off release / pre- or post-deploy scripts can't undo or pre-empt them
    migrations  unversioned files first, then migrations by version (V1_2__x.sql, 0042_x.sql, 20240101_x.sql),
                whatever folder they are in, so an ALTER always runs after the CREATE it changes
    Synthetic files ("__removed__") always come first.
    """
    if path.startswith("__"):
        return (-1, natural_key(path))
    if layout == "ssdt":
        dirs = {seg.lower() for seg in path.split("/")[:-1]}
        return (1 if dirs & _SSDT_DEFINITION_DIRS else 0, natural_key(path))
    if layout == "migrations":
        name = path.rsplit("/", 1)[-1]
        for rx in _MIGRATION_VERSION:
            m = rx.match(name)
            if m:
                return (1, tuple(int(p) for p in re.split(r"[._]", m.group(1))), natural_key(path))
        return (0, (), natural_key(path))
    return (0, natural_key(path))


def build_graph(facts: dict[tuple[str, str], FileFacts], base_schema: Optional[dict] = None,
                schema_overlay: Optional[list[FileFacts]] = None, sql_layout: str = "path",
                base_facts: Optional[dict[tuple[str, str], FileFacts]] = None) -> GraphBundle:
    """Build a linked graph.

    Without `base_schema` the schema is replayed from every SQL file and then the dev
    DB snapshot. With it (PR overlay), only `schema_overlay` files are replayed on top
    (`base_facts`: the facts `base_schema` was built from, used to keep the dev DB's structure).
    """
    if sql_layout == "auto":
        sql_layout = detect_sql_layout(facts)
    order = lambda f: sql_sort_key(f.path, sql_layout)  # noqa: E731
    if base_schema is None:
        sql_files = sorted((f for f in facts.values() if f.repo == DATABASE), key=order)
        devdb = [f for f in facts.values() if f.repo == DEVDB and f.path == DEVDB_PATH]
        schema = build_schema([(f.repo, f.path, f.extra.get("ops", [])) for f in sql_files + devdb])
    else:
        overlay = sorted(schema_overlay or [], key=order)
        schema = _overlay_schema(facts, base_schema, overlay, order, base_facts)

    g = KnowledgeGraph()
    code = [f for f in facts.values() if f.repo in (WEBAPP, WEBAPI)]
    refs = g.add_facts(code)
    refs += g.add_facts([schema_facts(schema)])
    ef = [f.extra["ef"] for f in code if f.repo == WEBAPI and "ef" in f.extra]
    link_graph(g, refs, ef)
    return GraphBundle(g, schema, facts, sql_layout)


def _overlay_schema(facts: dict[tuple[str, str], FileFacts], base_schema: dict, overlay: list[FileFacts],
                    order: Callable, base_facts: Optional[dict[tuple[str, str], FileFacts]] = None) -> dict:
    """develop schema + the PR's SQL ops.

    The PR's ops are replayed on top of the final develop schema, except for tables the PR (re)creates: a
    CREATE TABLE replaces the whole table, which would erase columns that other files (later ALTER … ADD scripts,
    other definition files) contribute. Those tables are recomputed by replaying, in layout order, every SQL file
    that touches them — develop's files with the PR's versions substituted (`facts` already holds them) — exactly
    as the baseline would be built after merging. With `base_facts` the same replay is done for develop's own files
    and only the difference between the two replays (the PR's change) is applied to the develop table, so the
    structure the dev DB snapshot gave it (its type spellings, drift columns) is kept. PR ops on those tables that
    sort before the defining file are still applied on top, so a PR's own migration is never pre-empted by the
    definition it changes."""
    recreated = {o["table"] for f in overlay if not f.path.startswith("__")
                 for o in f.extra.get("ops", []) if o["op"] == "create_table"}
    if not recreated:
        return build_schema([(f.repo, f.path, f.extra.get("ops", [])) for f in overlay], base=base_schema)
    base = copy.deepcopy(base_schema)
    touching = lambda ops: [o for o in ops if o.get("table") in recreated]  # noqa: E731

    def replay_of(all_facts: dict) -> tuple[dict, list[FileFacts]]:
        files = sorted((f for f in all_facts.values() if f.repo == DATABASE), key=order)
        return build_schema([(f.repo, f.path, touching(f.extra.get("ops", []))) for f in files]), files

    replay, sql_files = replay_of(facts)
    old_tables = replay_of(base_facts)[0]["tables"] if base_facts is not None else {}
    create_pos: dict[str, tuple] = {}
    for f in sql_files:
        for o in f.extra.get("ops", []):
            if o["op"] == "create_table" and o["table"] in recreated:
                create_pos[o["table"]] = order(f)
    for t in recreated:
        new, old, cur = replay["tables"].get(t), old_tables.get(t), base["tables"].get(t)
        if new is None:
            base["tables"].pop(t, None)
            continue
        if old is not None and cur is not None:
            base["tables"][t] = _apply_table_delta(cur, old, new)
            continue
        for cname, c in (cur or {}).get("columns", {}).items():
            if c.get("repo") == DEVDB and cname not in new["columns"]:
                new["columns"][cname] = c          # dev-DB-only (drift) columns are not the PR's doing
        base["tables"][t] = new

    def still_to_apply(f: FileFacts) -> list[dict]:
        out = []
        for o in f.extra.get("ops", []):
            t = o.get("table")
            if t in recreated and not f.path.startswith("__") and (t not in create_pos or order(f) >= create_pos[t]):
                continue                           # already part of the replay above
            out.append(o)
        return out
    return build_schema([(f.repo, f.path, still_to_apply(f)) for f in overlay], base=base)


_LOC_KEYS = {"repo", "file", "line", "changed_by", "added", "line_delta"}
_COL_KEYS = ("name", "type", "nullable", "default", "identity", "pk", "unique", "computed", "fk")


def _strip_loc(x):
    if isinstance(x, dict):
        return {k: _strip_loc(v) for k, v in x.items() if k not in _LOC_KEYS}
    if isinstance(x, list):
        return [_strip_loc(v) for v in x]
    return x


def _col_value(key: str, v):
    return canonical_type(v) if key == "type" else v


def _apply_table_delta(cur: dict, old: dict, new: dict) -> dict:
    """`cur` (the develop table, possibly shaped by the dev DB snapshot) changed the way the PR changed it: `old`
    and `new` are the same replay of the repo's files before and after the PR, so their difference is the PR's."""
    out = copy.deepcopy(cur)
    out["key"], out["name"] = new["key"], new["name"]
    if cur.get("repo") != DEVDB:
        out.update({k: new[k] for k in ("repo", "file", "line") if k in new})
    oc, nc, cc = old["columns"], new["columns"], cur["columns"]
    cols: dict = {}
    for name, ncol in nc.items():
        ocol, ccol = oc.get(name), cc.get(name)
        if ocol is None:
            cols[name] = ncol                                  # added by the PR
            continue
        changed = {k: ncol.get(k) for k in _COL_KEYS if _col_value(k, ncol.get(k)) != _col_value(k, ocol.get(k))}
        if ccol is None:
            if changed:
                cols[name] = ncol                              # not in the develop table, but the PR changes it
            continue
        merged = {**ccol, **changed}
        if ccol.get("repo") != DEVDB:                          # follow the PR file's line numbers
            merged.update({k: ncol[k] for k in ("repo", "file", "line") if k in ncol})
        if changed:
            merged["changed_by"] = ncol.get("changed_by")
        cols[name] = merged
    for name, ccol in cc.items():
        if name not in nc and name not in oc:
            cols[name] = ccol                                  # dev-DB drift / other overlays: not the PR's doing
    out["columns"] = cols
    for key in ("uniques", "fks", "indexes", "constraint_changes"):
        o = [_strip_loc(x) for x in old.get(key, [])]
        n = new.get(key, [])
        ns = [_strip_loc(x) for x in n]
        removed = [x for x in o if x not in ns]
        added = [x for x, sx in zip(n, ns) if sx not in o]
        if removed or added:
            out[key] = [x for x in cur.get(key, []) if _strip_loc(x) not in removed] + added
    return out


def overlay_many(base: GraphBundle, changes_by_role: dict[str, list]) -> GraphBundle:
    """'develop + these changes': replace the changed files' facts for every role and re-link once."""
    facts = dict(base.facts)
    sql_overlay: list[tuple[FileFacts, list[dict]]] = []      # (file facts, the ops the PR adds or changes)
    sql_gone: dict[str, set] = {"tables": set(), "modules": set(), "types": set()}
    for role, changes in changes_by_role.items():
        for ch in changes:
            prev = facts.get((role, ch.old_path or ch.path))       # this file as the graph knows it now
            if ch.old_path:
                facts.pop((role, ch.old_path), None)
            if not wants_file(role, ch.path):
                continue
            if ch.status == "deleted":
                facts.pop((role, ch.path), None)
                if role == DATABASE and prev is not None:
                    _collect_sql_defs(prev, sql_gone)
                continue
            text = getattr(ch, "merged_content", None)
            f = index_file(role, ch.path, text if text is not None else (ch.head_content or ""))
            if text is not None:
                _to_head_lines(f, ch)
            if role == DATABASE and prev is not None:
                _collect_sql_defs(prev, sql_gone, minus=f)
            elif prev is not None and ch.base_content is not None:
                f = _keep_foreign_nodes(role, ch, prev, f)
            facts[(role, ch.path)] = f
            if role == DATABASE:
                sql_overlay.append((f, pr_sql_ops(ch, f.extra.get("ops", []), prev)))
    # Objects whose defining SQL file was deleted (or no longer defines them) are dropped, unless
    # another file still defines them. Without this, deleting Tables/X.sql leaves X in the schema.
    still: dict[str, set] = {"tables": set(), "modules": set(), "types": set()}
    for (r, _), f in facts.items():
        if r == DATABASE:
            _collect_sql_defs(f, still)
    drops = [{"op": "drop_table", "table": t} for t in sql_gone["tables"] - still["tables"]] + \
            [{"op": "drop_module", "name": m} for m in sql_gone["modules"] - still["modules"]] + \
            [{"op": "drop_type", "type": t} for t in sql_gone["types"] - still["types"]]
    # SSDT: the definition files are the source of truth. A release / pre- or post-deploy script never overrides an
    # object that has a definition file (the data-loss rule still looks at what such a script does).
    defined = _ssdt_definitions(facts) if base.sql_layout == "ssdt" else None
    overlay = []
    for f, ops in sql_overlay:
        if defined is not None and not is_ssdt_definition(f.path):
            ops = [o for o in ops if not (_op_targets(o) & defined)]
        overlay.append(FileFacts(f.repo, f.path, extra={"ops": ops}))
    if drops:
        overlay.insert(0, FileFacts(DATABASE, "__removed__", extra={"ops": drops}))
    return build_graph(facts, base_schema=base.schema, schema_overlay=overlay, sql_layout=base.sql_layout,
                       base_facts=base.facts)


def _op_key(op: dict) -> str:
    return json.dumps(_strip_loc(op), sort_keys=True, default=str)


def pr_sql_ops(ch, ops: list[dict], prev: Optional[FileFacts] = None) -> list[dict]:
    """The ops of a changed SQL file that the PR adds or changes. An op already in the version of the file the
    develop schema was built from (`prev`; else the PR's base version) is part of the develop schema; replaying it
    again on top of develop would undo whatever came after it (a touched release script re-dropping a proc or
    re-narrowing a column). A new file contributes all its ops."""
    if prev is not None:
        known = {_op_key(o) for o in prev.extra.get("ops", [])}
    elif getattr(ch, "base_content", None) is not None and ch.status != "added":
        known = {_op_key(o) for o in index_file(DATABASE, ch.old_path or ch.path, ch.base_content).extra.get("ops", [])}
    else:
        return list(ops)
    return [o for o in ops if _op_key(o) not in known]


def is_ssdt_definition(path: str) -> bool:
    return not path.startswith("__") and bool({seg.lower() for seg in path.split("/")[:-1]} & _SSDT_DEFINITION_DIRS)


def _op_targets(op: dict) -> set[tuple[str, str]]:
    out = set()
    if op.get("table"):
        out.add(("table", op["table"]))
    if op.get("type"):
        out.add(("type", op["type"]))
    if op["op"] in ("module", "drop_module") and op.get("name"):
        out.add(("module", op["name"]))
    return out


def _ssdt_definitions(facts: dict[tuple[str, str], FileFacts]) -> set[tuple[str, str]]:
    """Objects defined by an SSDT definition file (Tables/, Stored Procedures/, User Defined Types/ …)."""
    out: set[tuple[str, str]] = set()
    for (r, path), f in facts.items():
        if r != DATABASE or not is_ssdt_definition(path):
            continue
        for o in f.extra.get("ops", []):
            if o["op"] == "create_table":
                out.add(("table", o["table"]))
            elif o["op"] == "module":
                out.add(("module", o["name"]))
            elif o["op"] == "create_type":
                out.add(("type", o["type"]))
    return out


def _to_head_lines(f: FileFacts, ch) -> None:
    """The graph is built from the merged file (develop + PR) when develop moved on, but the platform shows and
    anchors comments on the PR head file. Translate every line number to the head file once, here, so all rules
    and inline comments use head lines."""
    if not hasattr(ch, "head_line"):
        return
    for n in f.nodes:
        n.line, n.end_line = ch.head_line(n.line), ch.head_line(n.end_line)
    for r in f.refs:
        if r.data.get("line"):
            r.data["line"] = ch.head_line(r.data["line"])
    for op in f.extra.get("ops", []):
        if op.get("line"):
            op["line"] = ch.head_line(op["line"])
        cols = [c for c in op.get("columns", []) if isinstance(c, dict)]
        if isinstance(op.get("column"), dict):
            cols.append(op["column"])
        for c in cols:
            if c.get("line"):
                c["line"] = ch.head_line(c["line"])


def _collect_sql_defs(f: FileFacts, into: dict, minus: Optional[FileFacts] = None) -> None:
    def defs(ff):
        ops = ff.extra.get("ops", []) if ff else []
        return ({o["table"] for o in ops if o["op"] == "create_table"}, {o["name"] for o in ops if o["op"] == "module"},
                {o["type"] for o in ops if o["op"] == "create_type"})
    t, m, ty = defs(f)
    if minus is not None:
        t2, m2, ty2 = defs(minus)
        t, m, ty = t - t2, m - m2, ty - ty2
    into["tables"] |= t
    into["modules"] |= m
    into.setdefault("types", set()).update(ty)


def _keep_foreign_nodes(role: str, ch, prev: FileFacts, f: FileFacts) -> FileFacts:
    """Keep definitions this PR never had. `prev` (develop, or develop + related PRs) may contain members added
    after the PR branched, or by a sibling PR. The PR did not remove them, so they must not disappear."""
    own_base = {n.id for n in index_file(role, ch.old_path or ch.path, ch.base_content).nodes}
    have = {n.id for n in f.nodes}
    keep = {n.id for n in prev.nodes if n.id not in own_base and n.id not in have}
    if not keep:
        return f
    return FileFacts(f.repo, f.path,
                     f.nodes + [n for n in prev.nodes if n.id in keep],
                     f.edges + [e for e in prev.edges if e.src in keep or e.dst in keep],
                     f.refs + [r for r in prev.refs if r.src in keep], f.extra)


def overlay_facts(base: GraphBundle, role: str, changes: list) -> GraphBundle:
    """'develop + this PR': replace the changed files' facts and re-link."""
    return overlay_many(base, {role: changes})

