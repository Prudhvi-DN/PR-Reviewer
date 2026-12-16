"""Local web UI: run reviews, watch each pipeline step, explore results and the graph.

Standard library only (ThreadingHTTPServer). Reviews run one at a time in a worker
thread; the page polls /api/reviews/<id> for live step updates. Finished reviews are
saved next to the graph cache so the history survives restarts.
"""
from __future__ import annotations

import copy
import json
import mimetypes
import os
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from ..analysis.secrets import redact
from ..config import REPO_ROLES, get_settings, severity_rank
from ..gitio import GitError, GitRepo, check_ref

STATIC = Path(__file__).parent / "static"
mimetypes.add_type("font/woff2", ".woff2")  # slim images ship no MIME table

STEPS = [
    ("fetch", "Fetch latest develop", "git fetch origin develop in all three repos"),
    ("index", "Update knowledge graph", "re-parse only files that changed on develop"),
    ("changes", "Load PR changes", "changed files from Azure DevOps / GitHub or local git"),
    ("related", "Find related PRs", "other PRs of the same feature: linked work items, PBI number, or added by hand"),
    ("graph", "Build baseline graph", "develop: UI ↔ API ↔ DB knowledge graph"),
    ("overlay", "Apply PR to graph", "develop + this PR"),
    ("diff", "Semantic diff", "what changed: nodes, signatures, contracts, schema"),
    ("impact", "Blast radius", "everything that depends on the change"),
    ("rules", "Breaking-change checks", "deterministic cross-layer rules"),
    ("llm", "AI review report", "OpenAI: code changes + knowledge-graph context only"),
    ("risk", "Defect-risk score", "findings, AI review, blast radius, churn, history, tests"),
]


class Conflict(Exception):
    """The request conflicts with the current state (HTTP 409)."""


@dataclass
class Job:
    id: str
    request: dict
    title: str
    created: float = field(default_factory=time.time)
    status: str = "queued"          # queued | running | done | failed
    steps: dict = field(default_factory=lambda: {k: {"key": k, "label": l, "hint": h, "status": "pending"}
                                                 for k, l, h in STEPS})
    logs: list = field(default_factory=list)
    result: Optional[dict] = None
    error: Optional[str] = None
    finished: Optional[float] = None
    posted: Optional[dict] = None
    # live objects (not persisted) — needed to post comments to the PR
    _cs: Any = None
    _review: Any = None
    _platform: Any = None
    _llm_ok: bool = False
    # Guards steps/logs: the worker thread updates them while HTTP threads serialise the job.
    _lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    def summary(self) -> dict:
        r = self.result or {}
        doc = r.get("document") or {}
        return {"id": self.id, "title": self.title, "status": self.status, "created": self.created,
                "finished": self.finished, "mode": self.request.get("mode"), "repo": (r.get("pr") or {}).get("repo")
                or self.request.get("repo"), "risk": r.get("risk"), "error": self.error,
                "verdict": doc.get("verdict"), "issues": len(doc.get("issues", [])),
                "regressions": len(doc.get("regressions", []))}

    def to_dict(self) -> dict:
        with self._lock:   # a snapshot: the worker may be updating a step while this is serialised
            steps = copy.deepcopy([self.steps[k] for k, _, _ in STEPS if k in self.steps])
            logs = list(self.logs[-300:])
        return {**self.summary(), "request": self.request, "steps": steps,
                "logs": logs, "result": self.result, "posted": self.posted,
                "comments": comment_preview(self.result),
                "can_post": self.request.get("mode") == "pr" and self._review is not None}


def comment_preview(result: Optional[dict]) -> Optional[dict]:
    """What posting would put on the pull request: the summary comment and the inline comments (markdown), for the
    "View PR comment" window. Built from the stored document, so reviews saved before this feature show it too."""
    doc = (result or {}).get("document")
    if not doc:
        return None
    from ..report import render_inline, render_markdown

    min_sev = get_settings().inline_min_severity
    inline = [i for i in doc.get("issues", []) + doc.get("regressions", [])
              if i["location"]["file"] and i["location"]["line"] and severity_rank(i["severity"]) <= severity_rank(min_sev)]
    return {"summary": result.get("markdown") or render_markdown(doc), "min_severity": min_sev,
            "inline": [{"file": i["location"]["file"], "line": i["location"]["line"], "severity": i["severity"],
                        "title": i.get("title", ""), "markdown": render_inline(i)} for i in inline]}


class App:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.jobs_lock = threading.Lock()     # guards self.jobs (HTTP threads read it while workers add to it)
        self.post_locks: dict[str, threading.Lock] = {}   # one post at a time per pull request
        self.lock = threading.Lock()          # one review at a time (shared graph cache)
        self.graph_cache: tuple[Any, Any] = (None, None)
        s = get_settings()
        self.history_dir = Path(s.graph_path).parent / "reviews"
        self.history_dir.mkdir(parents=True, exist_ok=True)
        for f in sorted(self.history_dir.glob("*.json"))[-50:]:
            try:
                d = json.loads(f.read_text())
                steps = {st["key"]: st for st in d["steps"]} if isinstance(d["steps"], list) else d["steps"]
                job = Job(d["id"], d["request"], d["title"], d["created"], d["status"], steps, d.get("logs", []),
                          d.get("result"), d.get("error"), d.get("finished"), d.get("posted"))
                self.jobs[job.id] = job
            except Exception:
                continue

    # ── jobs ──
    def start(self, req: dict) -> Job:
        missing = get_settings().ai_missing()   # the AI review is mandatory: no run without it
        if missing:
            raise ValueError(missing)
        mode = req.get("mode")
        if mode == "pr":
            if not req.get("pr_url"):
                raise ValueError("PR URL is required")
            title = req["pr_url"].rstrip("/").split("/_git/")[-1].split("github.com/")[-1]
        elif mode == "local":
            if req.get("repo") not in REPO_ROLES or not req.get("head"):
                raise ValueError("Pick a repo and a branch")
            try:   # a branch value starting with '-' would be read by git as an option
                check_ref(str(req["head"]))
            except GitError as exc:
                raise ValueError(str(exc)) from None
            layer = {"webapp": "Angular app", "webapi": "Web API", "database": "Database"}[req["repo"]]
            title = f"{layer}: {req['head'].removeprefix('origin/')}"
        else:
            raise ValueError("mode must be 'pr' or 'local'")
        job = Job(time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6], req, title)
        with self.jobs_lock:
            self.jobs[job.id] = job
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job

    def _run(self, job: Job) -> None:
        from ..analysis.changeset import changeset_from_git
        from ..analysis.engine import review
        from ..builder import repo_for, sync_baseline
        from ..platforms import detect_role, get_platform, out_of_scope, parse_pr_url, web_link_factory
        from ..related import resolve_related
        from ..report import build_document, render_markdown

        def log(msg: str) -> None:
            with job._lock:
                job.logs.append({"t": time.time(), "msg": redact(msg)})

        def progress(step: str, status: str, detail: dict) -> None:
            with job._lock:
                st = job.steps.get(step)
                if st is None:
                    return
                now = time.time()
                if status == "running":
                    st["started"] = now
                elif "started" in st:
                    st["ms"] = detail.get("ms") or int((now - st["started"]) * 1000)
                st["status"] = status
                st["detail"] = {k: (redact(v) if k == "error" and isinstance(v, str) else v)
                                for k, v in detail.items() if k != "ms"}

        with self.lock:
            job.status = "running"
            s = get_settings()
            req = job.request
            try:
                require = req.get("repo") or None
                if req["mode"] == "pr":  # cheap scope check before fetching develop or downloading any file
                    pr0 = parse_pr_url(req["pr_url"], s.github_api_url, s.host_list("github"), s.host_list("azure"))
                    target = get_platform(pr0, s).target_branch()
                    reason = out_of_scope(s, target)
                    if reason:
                        job.status, job.error = "skipped", reason
                        log(reason)
                        return
                    s = s.for_branch(target)  # compared with the branch it targets: develop, release/v1.34, …
                    require = require or detect_role(s, pr0.repo_name)
                elif req.get("target"):
                    s = s.for_branch(req["target"])
                sync_baseline(s, offline=bool(req.get("offline")) or None, log=log, progress=progress,
                              require=require if require in REPO_ROLES else None)
                self.graph_cache = (None, None)
                progress("changes", "running", {})
                link = None
                platform = None
                if req["mode"] == "pr":
                    pr = parse_pr_url(req["pr_url"], s.github_api_url, s.host_list("github"), s.host_list("azure"))
                    role = req.get("repo") or detect_role(s, pr.repo_name)
                    if role not in REPO_ROLES:
                        raise ValueError(f"Can't tell which repo '{pr.repo_name}' is; set PRR_REPO_MAP or pick the repo")
                    platform = get_platform(pr, s)
                    cs = platform.fetch_changeset(role)
                    job._platform = platform
                    link = web_link_factory(s, pr, role, cs.head_sha)
                    job.title = f"{pr.repo_name} #{pr.number}: {cs.title}"
                else:
                    role = req["repo"]
                    git = repo_for(s, role)
                    base = git.resolve_base_ref(s.base_ref if s.base_ref != "WORKTREE" else "", s.base_branch)
                    cs = changeset_from_git(git, role, base, req["head"], max_files=s.max_changed_files)
                    link = web_link_factory(s, None, role, cs.head_sha)
                    if not cs.files:
                        raise ValueError(f"No changes between {req['head']} and {base}")
                big = s.too_large(cs)
                if big:
                    raise ValueError(big)
                progress("changes", "done", {"files": len(cs.files), "lines": cs.lines_changed, "repo": role,
                                             "source": cs.source_branch, "target": cs.target_branch})
                progress("related", "running", {})
                manual = [u for u in (req.get("related") or []) if u.strip()]
                related, related_notes = resolve_related(s, getattr(job, "_platform", None), cs, role, manual,
                                                         bool(req.get("auto_related", True)) and req["mode"] == "pr", log)
                progress("related", "done", {"found": len(related), "prs": [f"#{r.number} {r.repo_name}" for r in related],
                                             "notes": related_notes[:3]})
                result = review(s, cs, log=log, progress=progress, related=related)
                result.notes = related_notes + result.notes
                if req.get("offline"):
                    result.notes.insert(0, f"Run offline: {s.base_branch} was not fetched, so the baseline may be stale.")
                doc = build_document(result, link)
                job._cs, job._review = cs, doc
                job._llm_ok = bool(result.llm.get("called")) and not result.llm.get("error")
                out = result.to_dict(detailed=True)
                for key in ("findings", "files", "changes", "llm_prompt", "impact", "summary", "report", "notes"):
                    out.pop(key, None)  # the document has what the UI needs; keep history free of diffs and prompts
                out["document"] = doc
                out["markdown"] = render_markdown(doc)
                job.result = out
                job.status = "done"
            except Exception as exc:
                job.status, job.error = "failed", redact(str(exc))
                log(traceback.format_exc(limit=3))
                with job._lock:
                    for st in job.steps.values():
                        if st["status"] == "running":
                            st["status"] = "failed"
            finally:
                job.finished = time.time()
                self._save(job)

    def _save(self, job: Job) -> None:
        d = job.to_dict()
        d.pop("can_post", None)
        (self.history_dir / f"{job.id}.json").write_text(json.dumps(d))

    def job(self, job_id: str) -> Optional[Job]:
        with self.jobs_lock:
            return self.jobs.get(job_id)

    def job_list(self, limit: int = 50) -> list[Job]:
        """Newest first, from a snapshot (a worker may add a job while the list is being built)."""
        with self.jobs_lock:
            jobs = list(self.jobs.values())
        return sorted(jobs, key=lambda j: -j.created)[:limit]

    def _post_lock(self, key: str) -> threading.Lock:
        with self.jobs_lock:
            return self.post_locks.setdefault(key, threading.Lock())

    def post(self, job_id: str) -> dict:
        from ..report import fingerprints, pr_status, render_markdown

        job = self.job(job_id)
        if job is None:
            raise ValueError("Review not found")
        if job._review is None or job._platform is None:
            raise ValueError("Only pull-request reviews from this session can be posted (run the review again)")
        s = get_settings()
        doc, cs = job._review, job._cs
        # Posts for the same pull request run one after another: the second one sees the first one's threads and
        # adds no duplicate comments.
        with self._post_lock(getattr(cs, "url", "") or job_id):
            current = job._platform.head_sha() if hasattr(job._platform, "head_sha") else cs.head_sha
            if cs.head_sha and current and current != cs.head_sha:
                raise Conflict(f"The pull request has new commits since this review ({cs.head_sha[:8]} → {current[:8]}); "
                               f"run the review again before posting it.")
            inline = [i for i in doc["issues"] + doc["regressions"]
                      if i["location"]["file"] and i["location"]["line"]
                      and severity_rank(i["severity"]) <= severity_rank(s.inline_min_severity)]
            status = pr_status(doc, s.fail_on)
            job.posted = job._platform.post(cs, render_markdown(doc), inline, status, current=fingerprints(doc),
                                            llm_ok=job._llm_ok)
            self._save(job)
        return job.posted

    # ── info ──
    def status(self) -> dict:
        from ..graph.store import FactStore

        s = get_settings()
        repos = {}
        store = FactStore(s.graph_path)
        try:
            for role in REPO_ROLES:
                path = s.repo_path(role)
                meta = store.get_json(f"base:{role}", {}) or {}
                repos[role] = {"path": str(path) if path else None, "files": len(store.shas(role)), **meta}
            devdb = len(store.shas("devdb")) > 0
        finally:
            store.close()
        return {
            "base_branch": s.base_branch, "repos": repos, "devdb": devdb or bool(s.dev_db_connection),
            "llm": {"configured": bool(s.openai_api_key and s.openai_model), "model": s.openai_model,
                    "max_context_chars": s.llm_max_context_chars},
            "tokens": {"azure": bool(s.azure_devops_token or s.system_access_token), "github": bool(s.github_token)},
            "busy": self.lock.locked(),
            "steps": [{"key": k, "label": l, "hint": h} for k, l, h in STEPS],
        }

    def branches(self, role: str) -> list[dict]:
        s = get_settings()
        path = s.repo_path(role)
        if not path:
            return []
        out = GitRepo(path)._run("for-each-ref", "--sort=-committerdate",
                                 "--format=%(refname:short)\t%(committerdate:relative)\t%(subject)",
                                 "refs/heads", "refs/remotes/origin", check=False).decode(errors="replace")
        seen, rows = set(), []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            name = parts[0]
            short = name.removeprefix("origin/")
            if short in (s.base_branch, "HEAD", "origin") or name in seen:
                continue
            seen.add(name)
            rows.append({"name": name, "when": parts[1], "subject": parts[2][:120]})
            if len(rows) >= 300:
                break
        return rows

    def _graph(self):
        from ..builder import build_graph, load_facts

        g = self.graph_cache[0]
        if g is None:
            s = get_settings()
            g = build_graph(load_facts(s), sql_layout=s.sql_layout).graph
            self.graph_cache = (g, time.time())
        return g

    def _names(self):
        from ..analysis.feature_names import NameStore

        if getattr(self, "_name_store", None) is None:
            self._name_store = NameStore(Path(get_settings().graph_path).parent / "feature-names.json")
        return self._name_store

    def _aliases(self) -> dict[str, str]:
        """{box id: product name}: the AI-written and team-edited names, so a search finds a feature by what people call it."""
        return {k: v["name"] for k, v in list(self._names().data.items()) if v.get("name")}

    def feature(self, query: str, ids: str = "", depth: int = 3, direction: str = "both", mode: str = "product") -> dict:
        """Feature map. Product view: boxes named in plain words by the AI (saved), shared plumbing set aside.
        Developer view: code names, and procedures, views, triggers and internal classes drawn as well."""
        from ..analysis.feature_map import display_kind, feature_map, humanize, search_features

        dev = mode == "developer"
        g = self._graph()
        aliases = self._aliases()
        scored = search_features(g, query, dev=dev, aliases=aliases) if query.strip() else []
        found = [n for n, _ in scored]
        chosen = [i for i in ids.split(",") if i in g.nodes]
        if not chosen:   # default: the best few matches, skipping plain helper classes while anything better exists
            best = min((sc for _, sc in scored), default=0)
            good = [n for n, sc in scored if sc == best]
            by_repo: dict[str, list] = {}
            for n in good:
                by_repo.setdefault(n.repo, []).append(n)
            chosen = []
            for i in range(2):   # up to two best matches from each layer, so the map spans screens, services and data
                chosen += [lst[i].id for lst in by_repo.values() if len(lst) > i]
        found_out = [{"id": n.id, "label": n.name if dev else aliases.get(n.id) or humanize(n.name), "kind": display_kind(n, dev), "repo": n.repo} for n in found]
        if not chosen:
            return {"found": found_out, "map": None, "mode": mode}
        m = feature_map(g, chosen, max(1, min(int(depth), 5)), direction, dev)
        note = ""
        if not dev:
            note = self._name_map(g, m, found_out, found)
        return {"found": found_out, "chosen": chosen, "branch": getattr(get_settings(), "base_branch", ""), "map": m,
                "mode": mode, "names_note": note}

    def suggest(self, query: str, mode: str = "product", limit: int = 8) -> dict:
        """Search-as-you-type for the dependency map: the units a search would build the map around, best first."""
        from ..analysis.feature_map import display_kind, humanize, kind_label, search_features
        from ..analysis.layers import unit_layer

        if len(query.strip()) < 2:
            return {"items": []}
        dev = mode == "developer"
        g = self._graph()
        items = []
        aliases = self._aliases()
        for n, score in search_features(g, query, limit=max(1, min(int(limit), 20)), dev=dev, aliases=aliases):
            items.append({"id": n.id, "label": n.name if dev else aliases.get(n.id) or humanize(n.name), "technical": n.name,
                          "kind": display_kind(n, dev), "layer": unit_layer(kind_label(n), n.repo), "repo": n.repo,
                          "file": n.file, "exact": score == 0})
        return {"items": items}

    def impact(self, query: str, ids: str = "", depth: int = 3) -> dict:
        """Feature-level view for product teams: the other features connected to the one searched for, in plain names,
        with no layers. Shared plumbing the AI recognises is set aside."""
        from ..analysis.feature_map import _index, _parts, feature_dependencies, humanize, merge_duplicates, search_features
        from ..analysis.feature_names import name_boxes

        g = self._graph()
        aliases = self._aliases()
        scored = search_features(g, query, aliases=aliases) if query.strip() else []
        found = [n for n, _ in scored]
        chosen = [i for i in ids.split(",") if i in g.nodes]
        if not chosen and scored:   # the best match(es): screens first, since a person names a feature by its screen
            best = min(sc for _, sc in scored)
            good = [n for n, sc in scored if sc == best]
            screens = [n for n in good if n.kind == "ts_class"]
            chosen = [n.id for n in (screens or good)[:2]]
        found_out = [{"id": n.id, "label": aliases.get(n.id) or humanize(n.name), "repo": n.repo} for n in found]
        if not chosen:
            return {"found": found_out, "chosen": [], "impact": None}
        dep = feature_dependencies(g, chosen, max(1, min(int(depth), 5)))
        items = {x["id"]: x for x in dep["starts"] + dep["foundations"] + dep["features"]}
        idx = _index(g)
        label = {i: x["label"] for i, x in items.items()}
        asks = []
        for i, x in items.items():
            near = [label[v] for v in next((f["via"] for f in dep["features"] if f["id"] == i), []) if v in label]
            asks.append({"id": i, "technical": x["technical"], "kind": x["kind"], "file": x["file"], "parts": _parts(g, idx, i)[:8], "neighbours": near})
        names, note = name_boxes(get_settings(), self._names(), asks)
        starts = {x["id"] for x in dep["starts"]}
        shared = list(dep["shared"])
        for i, v in names.items():
            if i in items:
                items[i]["label"] = v["name"]
                items[i]["named_by"] = v["source"]
        drop = {i for i, v in names.items() if v["shared"] and i in items and i not in starts}
        if drop:
            shared = sorted(set(shared) | {items[i]["label"] for i in drop})[:12]
            dep["foundations"] = [x for x in dep["foundations"] if x["id"] not in drop]
            dep["features"] = [x for x in dep["features"] if x["id"] not in drop]
            for f in dep["features"]:
                f["via"] = [v for v in f["via"] if v not in drop]
            # a feature that was connected only through something set aside is not connected any more
            dep["features"] = [f for f in dep["features"] if f["via"] or f["relation"] in ("direct", "indirect", "relied")]
        dep["features"] = merge_duplicates(dep["features"])
        dep["shared"] = shared
        for f in found_out:
            v = names.get(f["id"])
            if v:
                f["label"] = v["name"]
        return {"found": found_out, "chosen": chosen, "impact": dep, "names_note": note,
                "branch": getattr(get_settings(), "base_branch", "")}

    # ── workflows: the named features of the product (features.json), and how they depend on each other ──
    def _feature_files(self) -> list[Path]:
        st = get_settings()
        files = [Path(st.graph_path).parent / "features.json"]                       # .prr/features.json: editable without a rebuild
        if st.review_rules:
            files.append(Path(st.review_rules) / "features.json")
        files += [Path("/app/review-rules/features.json"), Path(__file__).resolve().parents[3] / "review-rules" / "features.json",
                  Path.cwd() / "review-rules" / "features.json"]
        return files

    def _workflows(self):
        from ..analysis.workflows import Catalog, load_catalog

        g = self._graph()
        files = [f for f in self._feature_files() if f.exists()]
        key = (id(g), tuple((str(f), f.stat().st_mtime) for f in files[:1]))
        if getattr(self, "_wf_key", None) != key:
            self._wf = Catalog(g, load_catalog(*files))
            self._wf_key = key
        return self._wf

    def workflows(self) -> dict:
        from ..analysis.workflows import overview

        c = self._workflows()
        out = overview(c)
        out["source"] = next((str(f) for f in self._feature_files() if f.exists()), "")
        return out

    def workflow_impact(self, wid: str) -> dict:
        """The chosen workflow and the other workflows connected to it. No screens, APIs or tables: whole features."""
        from ..analysis.feature_names import name_boxes
        from ..analysis.workflows import workflow_impact

        c = self._workflows()
        if wid not in c.by_id:
            raise ValueError("unknown feature")
        dep = workflow_impact(c, wid)
        # the data a feature holds, and the data two features share, get plain names
        data = [x for x in dep["foundations"] + dep["items"] if not x["technical"].lower().startswith(("audit.", "staging."))]
        asks = [{"id": x["id"], "technical": x["technical"], "kind": x["kind"], "file": x["file"], "parts": x["parts"][:8], "neighbours": []} for x in data]
        names, note = name_boxes(get_settings(), self._names(), asks)
        for x in dep["foundations"] + dep["items"]:
            v = names.get(x["id"])
            if v:
                x["label"], x["named_by"] = v["name"], v["source"]
        seen: set[str] = set()
        keep = []
        for x in dep["foundations"]:
            low = x["technical"].lower()
            if low.startswith(("audit.", "staging.")) or x["label"].lower() in seen:
                continue
            seen.add(x["label"].lower())
            keep.append(x)
        dep["foundations"] = keep[:8]
        return {"found": [{"id": wid, "label": c.by_id[wid]["name"]}], "chosen": [wid], "impact": dep, "names_note": note,
                "branch": getattr(get_settings(), "base_branch", ""), "workflow": True}

    def assess_change(self, query: str, ids: str, description: str, depth: int = 3, workflow: str = "") -> dict:
        from ..analysis.feature_assess import assess

        description = (description or "").strip()
        if not description:
            raise ValueError("Describe the change first.")
        data = self.workflow_impact(workflow) if workflow else self.impact(query, ids, depth)
        if not data.get("impact"):
            raise ValueError("Find a feature first.")
        result, note = assess(get_settings(), data["impact"], description)
        return {**result, "note": note}

    def _name_map(self, g, m: dict, found_out: list, found: list) -> str:
        """Give the boxes (and the search matches) their product names; set shared plumbing aside. Returns a note when
        the AI could not be used."""
        from ..analysis.feature_map import _index, _parts, display_kind
        from ..analysis.feature_names import name_boxes

        by_id = {b["id"]: b for b in m["boxes"]}
        nb: dict[str, list[str]] = {}
        for l in m["links"]:
            nb.setdefault(l["source"], []).append(by_id[l["target"]]["technical"])
            nb.setdefault(l["target"], []).append(by_id[l["source"]]["technical"])
        asks = [{**b, "neighbours": nb.get(b["id"], [])} for b in m["boxes"]]
        idx = _index(g)
        known = set(by_id)
        for n in found:
            if n.id not in known:
                asks.append({"id": n.id, "technical": n.name, "kind": display_kind(n), "file": n.file,
                             "parts": _parts(g, idx, n.id)[:8], "neighbours": []})
        names, note = name_boxes(get_settings(), self._names(), asks)
        starts = {b["id"] for b in m["boxes"] if b["start"]}
        drop = {i for i, v in names.items() if v["shared"] and i in by_id and i not in starts}
        for b in m["boxes"]:
            v = names.get(b["id"])
            b["named_by"] = v["source"] if v else ""
            if v:
                b["label"] = v["name"]
        for f in found_out:
            v = names.get(f["id"])
            if v:
                f["label"] = v["name"]
        if drop:
            m["shared"] = sorted(set(m["shared"]) | {by_id[i]["label"] for i in drop})[:12]
            m["boxes"] = [b for b in m["boxes"] if b["id"] not in drop]
            m["links"] = [l for l in m["links"] if l["source"] not in drop and l["target"] not in drop]
            m["unchecked"] = sum(b["unchecked"] for b in m["boxes"])
        return note

    def rename_feature(self, box_id: str, name: str) -> dict:
        if box_id not in self._graph().nodes:
            raise ValueError("unknown box")
        e = self._names().put_edit(box_id, name)
        return {"name": e.get("name", ""), "source": e.get("source", "")}

    def explore(self, query: str, depth: int, direction: str = "both", node_id: str = "") -> dict:
        from ..analysis.diff import NodeChange
        from ..analysis.impact import compute_impact
        from ..analysis.relations import relations_graph

        depth = max(1, min(int(depth), 8))

        g = self._graph()
        matches = [g.nodes[node_id]] if node_id in g.nodes else g.find(query, limit=8)
        if not matches:
            return {"matches": [], "impacted": [], "graph": {"nodes": [], "edges": []}}
        changes = {n.id: NodeChange(n.id, "modified", n, n, ["query"]) for n in matches}
        imp = compute_impact(g, g, changes, max_depth=depth)
        items = sorted(imp.items.values(), key=lambda i: (i.depth, -i.confidence))[:400]
        return {
            "graph": relations_graph(g, [n.id for n in matches], depth, direction),
            "matches": [{"id": n.id, "kind": n.kind, "name": n.name, "repo": n.repo, "file": n.file, "line": n.line}
                        for n in matches],
            "impacted": [{"id": i.node.id, "kind": i.node.kind, "name": i.node.name, "repo": i.node.repo,
                          "file": i.node.file, "line": i.node.line, "depth": i.depth, "confidence": i.confidence}
                         for i in items],
        }


# Host names the UI answers to. A request for any other Host is a DNS-rebinding attempt (an attacker's domain
# resolving to 127.0.0.1). Extra names (e.g. a reverse proxy) can be added with PRR_UI_ALLOWED_HOSTS=a,b.
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


def _hostname(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def request_problem(method: str, headers) -> Optional[str]:
    """Why a request must be refused, or None. Protects the local UI (which acts with your Azure DevOps / GitHub token)
    from other web pages: cross-site requests (CSRF) and DNS rebinding."""
    allowed = _LOCAL_HOSTS | {h.strip().lower() for h in os.environ.get("PRR_UI_ALLOWED_HOSTS", "").split(",") if h.strip()}
    host = headers.get("Host") or ""
    if _hostname(host) not in allowed:
        return f"host '{host}' is not allowed"
    origin = headers.get("Origin")
    if origin is not None and origin.rstrip("/").lower() not in (f"http://{host.lower()}", f"https://{host.lower()}"):
        return f"cross-origin request from '{origin}' refused"
    if method == "POST" and (headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
        return "POST requests must be application/json"
    return None


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet
            pass

        def _refuse(self, method: str) -> bool:
            problem = request_problem(method, self.headers)
            if problem:
                self._json({"error": problem}, 403)
                return True
            return False

        def _json(self, data: Any, code: int = 200) -> None:
            body = json.dumps(data, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            if self._refuse("GET"):
                return
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path == "/api/status":
                    return self._json(app.status())
                if u.path == "/api/reviews":
                    return self._json([j.summary() for j in app.job_list(50)])
                if u.path.startswith("/api/reviews/"):
                    job = app.job(u.path.rsplit("/", 1)[-1])
                    return self._json(job.to_dict()) if job else self._json({"error": "not found"}, 404)
                if u.path == "/api/branches":
                    return self._json(app.branches(q.get("repo", "")))
                if u.path == "/api/feature":
                    return self._json(app.feature(q.get("q", ""), q.get("ids", ""), int(q.get("depth", 3)), q.get("dir", "both"), q.get("mode", "product")))
                if u.path == "/api/depmap/suggest":
                    return self._json(app.suggest(q.get("q", ""), q.get("mode", "product"), int(q.get("limit", 8))))
                if u.path == "/api/workflows":
                    return self._json(app.workflows())
                if u.path == "/api/workflows/impact":
                    return self._json(app.workflow_impact(q.get("id", "")))
                if u.path == "/api/impact":
                    return self._json(app.impact(q.get("q", ""), q.get("ids", ""), int(q.get("depth", 3))))
                if u.path == "/api/explore":
                    return self._json(app.explore(q.get("q", ""), int(q.get("depth", 3)), q.get("dir", "both"), q.get("id", "")))
                return self._static(u.path)
            except Exception as exc:
                return self._json({"error": redact(str(exc))}, 500)

        def do_POST(self):
            if self._refuse("POST"):
                return
            u = urlparse(self.path)
            try:
                if u.path == "/api/reviews":
                    return self._json(app.start(self._body()).to_dict(), 201)
                if u.path.startswith("/api/reviews/") and u.path.endswith("/post"):
                    return self._json(app.post(u.path.split("/")[3]))
                if u.path == "/api/impact/assess":
                    b = self._body()
                    return self._json(app.assess_change(str(b.get("q", "")), str(b.get("ids", "")), str(b.get("description", "")), int(b.get("depth", 3)), str(b.get("workflow", ""))))
                if u.path == "/api/feature/name":
                    b = self._body()
                    return self._json(app.rename_feature(str(b.get("id", "")), str(b.get("name", ""))))
                return self._json({"error": "not found"}, 404)
            except Conflict as exc:
                return self._json({"error": redact(str(exc))}, 409)
            except ValueError as exc:
                return self._json({"error": redact(str(exc))}, 400)
            except Exception as exc:
                return self._json({"error": redact(str(exc))}, 500)

        def _static(self, path: str) -> None:
            rel = "index.html" if path in ("", "/") else path.lstrip("/")
            f = (STATIC / rel).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                f = STATIC / "index.html"
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(str(f))[0] or "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def _warm(app: App) -> None:
    """Load the graph and its map index in the background, so the first dependency-map search is instant."""
    try:
        from ..analysis.feature_map import _index

        _index(app._graph())
    except Exception:
        pass    # no baseline yet: the first search builds it, as before


def serve(host: str = "127.0.0.1", port: int = 8080) -> None:
    app = App()
    threading.Thread(target=_warm, args=(app,), daemon=True, name="graph-warmup").start()
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"PR Reviewer UI on http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}", flush=True)
    httpd.serve_forever()
