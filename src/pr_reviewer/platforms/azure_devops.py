"""Azure DevOps (Azure Repos) REST provider."""
from __future__ import annotations

import base64
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import quote, unquote

import httpx

from ..analysis.changeset import ChangeSet, FileChange
from ..config import Settings
from ..gitio import decode_text
from ..report import AI_MARKER, SUMMARY_MARKER, render_inline
from . import FINGERPRINT, PullRequestRef, _error_consequence, ci_build_url, is_binary_path

API = {"api-version": "7.1"}
# Work-item ids in branch names and titles. Ids are unique across the organisation, so matching is on the id.
WORK_ITEM_TOKEN = re.compile(r"\b(?:PBI|US|BUG|FEATURE|TASK|AB)[-_ #]?(\d{3,})\b", re.I)
# A bare id as a whole branch segment ("feature/12345-add-x", "users/jdoe/12345", "Feature/PBI-12345/x"); only used on
# branch names, where a 4-7 digit segment is an id, not on free text where any number could match.
BRANCH_ID = re.compile(r"(?:^|/)(\d{4,7})(?=[-_/]|$)")


def work_item_ids(branch: str, text: str = "") -> set[str]:
    branch = branch.removeprefix("refs/heads/")
    ids = {m.group(1) for m in WORK_ITEM_TOKEN.finditer(f"{branch} {text}")}
    return ids | {m.group(1) for m in BRANCH_ID.finditer(branch)}


SUMMARY_PROPERTY = "PRReviewer.Kind"


class AzureDevOpsPlatform:
    def __init__(self, pr: PullRequestRef, settings: Settings):
        if settings.system_access_token:
            auth = f"Bearer {settings.system_access_token}"
        elif settings.azure_devops_token:
            auth = "Basic " + base64.b64encode(f":{settings.azure_devops_token}".encode()).decode()
        else:
            raise RuntimeError("Set AZURE_DEVOPS_TOKEN (a PAT) or run in Azure Pipelines with SYSTEM_ACCESSTOKEN")
        self.pr = pr
        self.root = f"{pr.org_url}/{quote(pr.project)}/_apis/git/repositories/{quote(pr.repo_name)}"
        self.pr_api = f"{self.root}/pullRequests/{pr.number}"
        self.http = httpx.Client(timeout=30, headers={"Authorization": auth})
        self._iteration: Optional[int] = None     # latest iteration id, once known (statuses are attached to it)
        self.max_files = settings.max_changed_files   # above this no file content is downloaded (too large to review)

    def _get(self, url: str, params: Optional[dict] = None) -> dict:
        r = self.http.get(url, params={**API, **(params or {})})
        r.raise_for_status()
        return r.json()

    def content(self, path: str, sha: str) -> Optional[str]:
        r = self.http.get(f"{self.root}/items", params={
            **API, "path": path, "versionDescriptor.version": sha, "versionDescriptor.versionType": "commit",
            "$format": "octetStream", "includeContent": "true"})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return decode_text(r.content)

    def _iteration_changes(self, iteration: int) -> list[dict]:
        """All change entries of an iteration. The API returns at most 2000 per call and pages with nextSkip/nextTop."""
        out, skip, top = [], 0, 2000
        for _ in range(100):
            page = self._get(f"{self.pr_api}/iterations/{iteration}/changes", {"$top": top, "$skip": skip, "$compareTo": 0})
            out += page.get("changeEntries", [])
            if not page.get("nextTop"):
                return out
            skip, top = page.get("nextSkip", skip + top), page["nextTop"]
        return out

    def fetch_changeset(self, role: str) -> ChangeSet:
        pull = self._get(self.pr_api)
        head_sha = pull["lastMergeSourceCommit"]["commitId"]
        iterations = self._get(f"{self.pr_api}/iterations")["value"]
        last = iterations[-1]
        self._iteration = int(last["id"])
        base_sha = (last.get("commonRefCommit") or {}).get("commitId") or pull["lastMergeTargetCommit"]["commitId"]
        entries = self._iteration_changes(last["id"])
        # When the target branch has moved since the PR branched, the platform's merge result (develop + PR) is the
        # correct state to build the graph from: the branch head alone would undo other people's later changes.
        merge_sha = (pull.get("lastMergeCommit") or {}).get("commitId")
        target_moved = pull["lastMergeTargetCommit"]["commitId"] != base_sha
        use_merge = bool(merge_sha) and merge_sha != head_sha and target_moved and pull.get("mergeStatus", "succeeded") == "succeeded"
        plan = []   # (path, status, old path)
        for entry in entries:
            item = entry.get("item", {})
            if item.get("gitObjectType", "blob") != "blob" or item.get("isFolder"):
                continue
            path = item["path"].lstrip("/")
            ctype = entry.get("changeType", "edit").lower()
            old = (entry.get("originalPath") or entry.get("sourceServerItem") or "").lstrip("/") or None
            status = "deleted" if "delete" in ctype else "added" if "add" in ctype else \
                "renamed" if "rename" in ctype else "modified"
            plan.append((path, status, old if status == "renamed" else None))

        too_large = len(plan) > self.max_files

        def load(p: tuple) -> FileChange:
            path, status, old = p
            if is_binary_path(path) or too_large:   # never parsed or scanned: don't download it
                return FileChange(path=path, status=status, old_path=old)
            return FileChange(
                path=path, status=status, old_path=old,
                base_content=None if status == "added" else self.content("/" + (old or path), base_sha),
                head_content=None if status == "deleted" else self.content("/" + path, head_sha),
                merged_content=self.content("/" + path, merge_sha) if use_merge and status in ("modified", "renamed") else None,
            )

        with ThreadPoolExecutor(max_workers=8) as pool:   # one file = up to three downloads; fetch files in parallel
            files = list(pool.map(load, plan))
        return ChangeSet(role=role, files=files, title=pull.get("title", ""), description=pull.get("description", ""),
                         url=self.pr.url, source_branch=pull.get("sourceRefName", "").removeprefix("refs/heads/"),
                         target_branch=pull.get("targetRefName", "").removeprefix("refs/heads/"), head_sha=head_sha,
                         meta={"merge_base": base_sha, "iteration": last["id"], "merged_with_target": use_merge,
                               "merge_status": pull.get("mergeStatus", ""),
                               "merge_conflicts": pull.get("mergeStatus") == "conflicts", "too_large": too_large})

    # ── related pull requests (same feature, other repos / other tasks) ──

    def _work_item(self, wid: int) -> dict:
        return self._get(f"{self.pr.org_url}/{quote(self.pr.project)}/_apis/wit/workitems/{wid}", {"$expand": "relations"})

    def related_candidates(self, target_branch: str, source_branch: str, title: str, description: str,
                           other_repos: dict[str, str], limit: int = 12) -> tuple[list[dict], list[str]]:
        """Active PRs of the same feature: through linked work items (task → parent PBI → sibling tasks → their PRs),
        then by PBI/story number in branch names and titles. Never raises; problems come back as notes."""
        notes: list[str] = []
        found: dict[tuple[str, int], dict] = {}
        target_ref = f"refs/heads/{target_branch}"

        def accept(pull: dict, via: str) -> None:
            repo = pull.get("repository", {})
            number = int(pull.get("pullRequestId", 0))
            key = (repo.get("name", "").lower(), number)
            if (not number or pull.get("status") != "active" or pull.get("targetRefName") != target_ref
                    or key == (self.pr.repo_name.lower(), self.pr.number) or key in found):
                return
            found[key] = {"repo_name": repo.get("name", ""), "project": repo.get("project", {}).get("name", self.pr.project),
                          "number": number, "title": pull.get("title", ""), "draft": bool(pull.get("isDraft")),
                          "source_branch": pull.get("sourceRefName", "").removeprefix("refs/heads/"), "via": via}

        # 1) work items: this PR's items, their parents, and every child of those parents
        try:
            ids = [int(w["id"]) for w in self._get(f"{self.pr_api}/workitems").get("value", [])]
            cache: dict[int, dict] = {}

            def wi(wid: int) -> dict:
                if wid not in cache:
                    cache[wid] = self._work_item(wid)
                return cache[wid]

            def linked(wid: int, rel_name: str) -> list[int]:
                return [int(r["url"].rsplit("/", 1)[-1]) for r in wi(wid).get("relations", []) if r.get("rel") == rel_name]

            family = set(ids)
            for wid in ids:
                for parent in linked(wid, "System.LinkTypes.Hierarchy-Reverse"):
                    family.add(parent)
                    family.update(linked(parent, "System.LinkTypes.Hierarchy-Forward"))
                family.update(linked(wid, "System.LinkTypes.Hierarchy-Forward"))
            pr_ids: set[int] = set()
            for wid in sorted(family)[:40]:
                for r in wi(wid).get("relations", []):
                    if r.get("rel") == "ArtifactLink" and (r.get("attributes") or {}).get("name") == "Pull Request":
                        tail = unquote(r["url"].rsplit("/", 1)[-1]).split("/")
                        if len(tail) == 3 and tail[2].isdigit():
                            pr_ids.add(int(tail[2]))
            for pid in sorted(pr_ids)[:limit * 3]:
                try:
                    accept(self._get(f"{self.pr.org_url}/_apis/git/pullrequests/{pid}"), "linked work item")
                except Exception:
                    continue
            if not ids:
                notes.append("This pull request has no linked work item, so related pull requests were looked up by name only.")
        except Exception as exc:  # 401/403 = token lacks "Work Items (Read)"
            status = getattr(getattr(exc, "response", None), "status_code", None)
            notes.append("Related pull requests could not be found through work items"
                         + (f" (HTTP {status}; the token needs the 'Work Items: Read' scope)" if status else f" ({exc})") + ".")

        # 2) fallback / complement: the PBI or story number in branch names and titles of the other repos' open PRs
        ids = work_item_ids(source_branch, f"{title} {description}")
        if ids:
            for role, repo_name in other_repos.items():
                try:
                    pulls = self._active_pulls(repo_name, target_ref)
                except Exception as exc:
                    notes.append(f"Open pull requests of {repo_name} could not be listed ({exc}).")
                    continue
                for pull in pulls:
                    theirs = work_item_ids(pull.get("sourceRefName", ""), f"{pull.get('title', '')} {pull.get('description') or ''}")
                    if ids & theirs:
                        accept(pull, "name match")
        return list(found.values())[:limit], notes

    def _active_pulls(self, repo_name: str, target_ref: str, page: int = 200, cap: int = 2000) -> list[dict]:
        """Active PRs of a repo into `target_ref`, paged with $skip until a short page (at most `cap`)."""
        url = f"{self.pr.org_url}/{quote(self.pr.project)}/_apis/git/repositories/{quote(repo_name)}/pullrequests"
        out: list[dict] = []
        while len(out) < cap:
            batch = self._get(url, {"searchCriteria.status": "active", "searchCriteria.targetRefName": target_ref,
                                    "$top": page, "$skip": len(out)}).get("value", [])
            out += batch
            if len(batch) < page:
                break
        return out[:cap]

    def target_branch(self) -> str:
        return self._get(self.pr_api).get("targetRefName", "").removeprefix("refs/heads/")

    def head_sha(self) -> str:
        """The PR's current source commit."""
        return self._get(self.pr_api)["lastMergeSourceCommit"]["commitId"]

    def set_status(self, state: str, description: str, iteration_id: Optional[int] = None) -> None:
        """PR status (failed / pending / succeeded / error / notApplicable) under the context pr-reviewer/risk. With
        `iteration_id` the status belongs to that iteration (push), so a new push does not inherit an old result."""
        body = {"state": state, "description": description[:140], "context": {"name": "risk", "genre": "pr-reviewer"}}
        if iteration_id:
            body["iterationId"] = int(iteration_id)
        if ci_build_url():
            body["targetUrl"] = ci_build_url()
        self.http.post(f"{self.pr_api}/statuses", params=API, json=body).raise_for_status()

    def _finding_threads(self, threads: list[dict]) -> dict[str, dict]:
        """fingerprint → thread, for the inline threads this tool created (marker on the first line of the first
        comment; a marker quoted further down, e.g. by AI text, does not count)."""
        out = {}
        for t in threads:
            if self._is_summary_thread(t):
                continue
            for c in t.get("comments", [])[:1]:
                m = FINGERPRINT.search((c.get("content") or "").lstrip().split("\n", 1)[0])
                if m:
                    out[m.group(1)] = t
        return out

    @staticmethod
    def _is_ai_thread(t: dict) -> bool:
        return any(AI_MARKER in (c.get("content") or "").split("\n", 1)[0] for c in (t.get("comments") or [])[:1])

    @staticmethod
    def _is_summary_thread(t: dict) -> bool:
        """The summary thread this tool created: tagged with our property, or (older threads) a PR-level thread whose
        first comment starts with the summary marker. An inline finding thread (file context, finding marker) never
        is, even when its text quotes the marker."""
        props = t.get("properties") or {}
        tag = props.get(SUMMARY_PROPERTY)
        if isinstance(tag, dict) and tag.get("$value") == "summary":
            return True
        comments = t.get("comments") or []
        if not comments or t.get("threadContext"):
            return False
        content = (comments[0].get("content") or "").lstrip()
        return content.startswith(SUMMARY_MARKER) and not FINGERPRINT.search(content.split("\n", 1)[0])

    def _upsert_summary(self, threads: list[dict], text: str) -> str:
        # The summary thread is created (and kept) closed: it stays visible on the PR but never blocks a
        # "Check for comment resolution" policy. Only inline finding threads are active.
        for t in threads:
            if not self._is_summary_thread(t):
                continue
            c = t["comments"][0]
            self.http.patch(f"{self.pr_api}/threads/{t['id']}/comments/{c['id']}", params=API,
                            json={"content": text}).raise_for_status()
            if t.get("status") in ("active", "pending", None):
                self._set_thread_status(t["id"], "closed")
            return "updated"
        self.http.post(f"{self.pr_api}/threads", params=API, json={
            "comments": [{"parentCommentId": 0, "content": text, "commentType": 1}],
            "status": "closed",
            "properties": {SUMMARY_PROPERTY: {"$type": "System.String", "$value": "summary"}}}).raise_for_status()
        return "created"

    def _set_thread_status(self, thread_id: int, status: str) -> bool:
        r = self.http.patch(f"{self.pr_api}/threads/{thread_id}", params=API, json={"status": status})
        return r.status_code in (200, 201)

    def post(self, cs: ChangeSet, summary: str, inline: list[dict], status: Optional[tuple[str, str]],
             current: Optional[set[str]] = None, llm_ok: bool = True) -> dict:
        """Update the summary comment, add inline comments for new issues, close the threads of issues that are gone
        (and reopen ones that came back), and set the PR status. `current` = fingerprints of every issue in this
        review (inline or not); threads are only closed when their issue is no longer reported at all. When the AI
        step did not run (`llm_ok=False`), threads of AI findings are left alone: their absence means nothing."""
        posted = {"summary": "", "inline": 0, "skipped_inline": 0, "resolved": 0, "reopened": 0}
        threads = self._get(f"{self.pr_api}/threads").get("value", [])
        posted["summary"] = self._upsert_summary(threads, summary)
        mine = self._finding_threads(threads)
        current = set(current) if current is not None else {i["fingerprint"] for i in inline}

        for item in inline:
            loc, fp = item["location"], item["fingerprint"]
            if fp in mine:
                t = mine[fp]
                if t.get("status") in ("fixed", "closed") and self._set_thread_status(t["id"], "active"):
                    posted["reopened"] += 1   # the issue is back; wontFix / byDesign are a person's decision: left alone
                continue
            fc = cs.file(loc["file"])
            if not loc["line"] or fc is None or (fc.head_content is not None and loc["line"] not in fc.hunk_lines):
                posted["skipped_inline"] += 1   # outside the diff: the issue is in the summary comment only
                continue
            r = self.http.post(f"{self.pr_api}/threads", params=API, json={
                "comments": [{"parentCommentId": 0, "content": render_inline(item), "commentType": 1}],
                "status": "active",
                "threadContext": {"filePath": "/" + loc["file"],
                                  "rightFileStart": {"line": loc["line"], "offset": 1},
                                  "rightFileEnd": {"line": loc["line"], "offset": 1}},
            })
            posted["inline" if r.status_code in (200, 201) else "skipped_inline"] += 1

        for fp, t in mine.items():
            if fp not in current and t.get("status") in ("active", "pending", None):
                if not llm_ok and self._is_ai_thread(t):
                    continue
                if self._set_thread_status(t["id"], "fixed"):
                    posted["resolved"] += 1
        if status:
            self.set_status(*status, iteration_id=cs.meta.get("iteration"))
        return posted

    def latest_iteration(self) -> Optional[int]:
        """Id of the PR's latest iteration (push), or None; statuses are attached to it."""
        if self._iteration is None:
            try:
                values = self._get(f"{self.pr_api}/iterations").get("value", [])
                self._iteration = int(values[-1]["id"]) if values else None
            except Exception:
                return None
        return self._iteration

    def post_error(self, message: str, blocking: bool = False) -> None:
        """The review could not run: say so on the pull request instead of leaving a green check. `blocking` (PRR_STRICT)
        says the check failed and blocks the pull request, matching the failed build; otherwise it does not block."""
        threads = self._get(f"{self.pr_api}/threads").get("value", [])
        self._upsert_summary(threads, f"{SUMMARY_MARKER}\n## Code Review: not completed\n\n"
                                      f"PR Reviewer could not review this pull request: {message}\n\n"
                                      + _error_consequence(blocking))
        self.set_status("error", f"Review not completed: {message}", iteration_id=self.latest_iteration())
