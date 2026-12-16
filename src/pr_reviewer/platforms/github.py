"""GitHub REST provider."""
from __future__ import annotations

import time
from typing import Optional
from urllib.parse import quote

import httpx

from ..analysis.changeset import ChangeSet, FileChange
from ..config import Settings
from ..report import SUMMARY_MARKER, finding_marker, render_inline
from . import PullRequestRef, _error_consequence, ci_build_url, is_binary_path

# GitHub computes `mergeable` / `merge_commit_sha` in the background after a push: poll a few times (≤ 10 s in all).
MERGEABLE_WAITS = (1.0, 2.0, 3.0, 4.0)


def is_summary(body: str) -> bool:
    """The summary comment this tool wrote: it starts with the summary marker (quoted markers further down never count)."""
    return (body or "").lstrip().startswith(SUMMARY_MARKER)

_STATUS = {"added": "added", "removed": "deleted", "modified": "modified", "renamed": "renamed",
           "changed": "modified", "copied": "added"}


class GitHubPlatform:
    def __init__(self, pr: PullRequestRef, settings: Settings):
        if not settings.github_token:
            raise RuntimeError("GITHUB_TOKEN is not set")
        self.pr = pr
        self.repo_api = f"{pr.api_url}/repos/{pr.owner}/{pr.repo_name}"
        self.http = httpx.Client(timeout=30, headers={
            "Authorization": f"Bearer {settings.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self._sleep = time.sleep   # injectable for tests
        self.max_files = settings.max_changed_files

    def _get(self, url: str, **kw) -> httpx.Response:
        r = self.http.get(url, **kw)
        r.raise_for_status()
        return r

    def _paged(self, url: str) -> list:
        out, page = [], 1
        while True:
            batch = self._get(url, params={"per_page": 100, "page": page}).json()
            out += batch
            if len(batch) < 100:
                return out
            page += 1

    def content(self, path: str, sha: str) -> Optional[str]:
        r = self.http.get(f"{self.repo_api}/contents/{quote(path)}", params={"ref": sha},
                          headers={"Accept": "application/vnd.github.raw"})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.text

    def _pull(self) -> dict:
        return self._get(f"{self.repo_api}/pulls/{self.pr.number}").json()

    def head_sha(self) -> str:
        """The PR's current head commit."""
        return self._pull()["head"]["sha"]

    def _merge_commit_ok(self, merge_sha: str, head_sha: str) -> bool:
        """The test-merge commit is current only if one of its parents is the PR head (it lags after a push)."""
        try:
            commit = self._get(f"{self.repo_api}/commits/{merge_sha}").json()
        except httpx.HTTPError:
            return False
        return head_sha in {p.get("sha") for p in commit.get("parents") or []}

    def fetch_changeset(self, role: str) -> ChangeSet:
        pull = self._pull()
        head_sha, base_sha = pull["head"]["sha"], pull["base"]["sha"]
        cmp = self._get(f"{self.repo_api}/compare/{base_sha}...{head_sha}").json()
        merge_base = cmp.get("merge_base_commit", {}).get("sha", base_sha)
        target_moved = merge_base != base_sha
        if target_moved and pull.get("merge_commit_sha") and pull.get("mergeable") is None:
            for wait in MERGEABLE_WAITS:
                self._sleep(wait)
                pull = self._pull()
                if pull.get("mergeable") is not None or pull["head"]["sha"] != head_sha:
                    break
            if pull["head"]["sha"] != head_sha:   # pushed meanwhile: review what we started with, from the head
                pull = {**pull, "mergeable": None}
        merge_sha = pull.get("merge_commit_sha") or ""
        use_merge = (bool(merge_sha) and merge_sha != head_sha and target_moved and pull.get("mergeable") is True
                     and self._merge_commit_ok(merge_sha, head_sha))
        files = []
        too_large = int(pull.get("changed_files") or 0) > self.max_files   # don't download a PR too large to review
        for f in self._paged(f"{self.repo_api}/pulls/{self.pr.number}/files"):
            status = _STATUS.get(f["status"], "modified")
            old = f.get("previous_filename")
            if is_binary_path(f["filename"]) or too_large:   # never parsed or scanned: don't download it
                files.append(FileChange(path=f["filename"], status=status, old_path=old))
                continue
            files.append(FileChange(
                path=f["filename"], status=status, old_path=old,
                base_content=None if status == "added" else self.content(old or f["filename"], merge_base),
                head_content=None if status == "deleted" else self.content(f["filename"], head_sha),
                merged_content=self.content(f["filename"], merge_sha) if use_merge and status in ("modified", "renamed") else None,
            ))
        return ChangeSet(role=role, files=files, title=pull.get("title", ""), description=pull.get("body") or "",
                         url=self.pr.url, source_branch=pull["head"]["ref"], target_branch=pull["base"]["ref"],
                         head_sha=head_sha, meta={"merge_base": merge_base, "merged_with_target": use_merge,
                                                  "merge_conflicts": pull.get("mergeable") is False,
                                                  "too_large": too_large})

    def target_branch(self) -> str:
        return self._get(f"{self.repo_api}/pulls/{self.pr.number}").json()["base"]["ref"]

    def set_status(self, state: str, description: str, sha: str = "") -> None:
        """Commit status. GitHub has no 'not applicable', so a skipped PR is reported as success."""
        head = sha or self.http.get(f"{self.repo_api}/pulls/{self.pr.number}").json()["head"]["sha"]
        gh_state = {"succeeded": "success", "notApplicable": "success", "failed": "failure",
                    "error": "error"}.get(state, "pending")
        body = {"state": gh_state, "context": "pr-reviewer/risk", "description": description[:140]}
        if ci_build_url():
            body["target_url"] = ci_build_url()
        self.http.post(f"{self.repo_api}/statuses/{head}", json=body).raise_for_status()

    def _upsert_summary(self, text: str) -> str:
        comments = self._paged(f"{self.repo_api}/issues/{self.pr.number}/comments")
        existing = next((c for c in comments if is_summary(c.get("body") or "")), None)
        if existing:
            self.http.patch(f"{self.repo_api}/issues/comments/{existing['id']}", json={"body": text}).raise_for_status()
            return "updated"
        self.http.post(f"{self.repo_api}/issues/{self.pr.number}/comments", json={"body": text}).raise_for_status()
        return "created"

    def post_error(self, message: str, blocking: bool = False) -> None:
        """The review could not run: say so on the pull request instead of leaving a green check. `blocking` (PRR_STRICT)
        says the check failed and blocks the pull request, matching the failed build; otherwise it does not block."""
        self._upsert_summary(f"{SUMMARY_MARKER}\n## Code Review: not completed\n\n"
                             f"PR Reviewer could not review this pull request: {message}\n\n"
                             + _error_consequence(blocking))
        self.set_status("error", f"Review not completed: {message}")

    def post(self, cs: ChangeSet, summary: str, inline: list[dict], status: Optional[tuple[str, str]],
             current: Optional[set[str]] = None, llm_ok: bool = True) -> dict:
        """Create or update the summary comment, add inline comments for new issues, set the commit status.
        (Resolving old review threads needs GitHub's GraphQL API and is not done here; `current` and `llm_ok` are
        accepted for parity with Azure DevOps.)"""
        posted = {"summary": self._upsert_summary(summary), "inline": 0, "skipped_inline": 0}

        review_comments = self._paged(f"{self.repo_api}/pulls/{self.pr.number}/comments")
        markers = {c.get("body", "").split("-->")[0] for c in review_comments if "prr:finding" in c.get("body", "")}
        for item in inline:
            loc = item["location"]
            if finding_marker(item["fingerprint"]).split("-->")[0] in markers:
                continue
            fc = cs.file(loc["file"])
            if fc is None or loc["line"] not in fc.hunk_lines:
                posted["skipped_inline"] += 1
                continue
            r = self.http.post(f"{self.repo_api}/pulls/{self.pr.number}/comments", json={
                "body": render_inline(item), "commit_id": cs.head_sha,
                "path": loc["file"], "line": loc["line"], "side": "RIGHT"})
            posted["inline" if r.status_code in (200, 201) else "skipped_inline"] += 1
        if status:
            self.set_status(*status, sha=cs.head_sha)
        return posted
