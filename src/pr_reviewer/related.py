"""Related pull requests: the other pieces of the same feature.

A feature is usually split over several repositories (Angular app, Web API, database) and often several
tasks, each with its own PR and its own branch name. Reviewing one PR against plain `develop` therefore
reports "stored procedure does not exist" for something that sits in the sibling database PR. This module
finds those siblings (linked work items, PBI numbers in names, or URLs given by hand) and fetches their
changes so the review can treat them as already present.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from .analysis.changeset import ChangeSet
from .config import REPO_ROLES, Settings
from .gitio import GitRepo
from .platforms import PullRequestRef, _repo_name_from_remote, detect_role, get_platform, parse_pr_url


@dataclass
class RelatedPR:
    role: str
    number: int
    repo_name: str
    title: str
    url: str
    via: str                       # linked work item | name match | added by hand
    changeset: ChangeSet
    draft: bool = False
    source_branch: str = ""

    @property
    def label(self) -> str:
        """'#123', or for a local branch given with `review-local --with`: "branch `x`"."""
        return f"#{self.number}" if self.number else f"branch `{self.source_branch or self.title}`"

    def summary(self) -> dict:
        return {"role": self.role, "number": self.number, "label": self.label, "repo": self.repo_name, "title": self.title,
                "url": self.url, "via": self.via, "draft": self.draft, "source_branch": self.source_branch,
                "files": len(self.changeset.files), "lines": self.changeset.lines_changed,
                "head_sha": self.changeset.head_sha[:8]}


def _other_repo_names(settings: Settings, role: str) -> dict[str, str]:
    out = {}
    for r in REPO_ROLES:
        path = settings.repo_path(r)
        if r == role or not path:
            continue
        repo = GitRepo(path)
        if repo.is_repo():
            out[r] = _repo_name_from_remote(repo.remote_url())
    return out


def resolve_related(settings: Settings, platform, cs: ChangeSet, role: str, manual_urls: Optional[list[str]] = None,
                    auto: bool = True, log: Callable[[str], None] = lambda _: None) -> tuple[list[RelatedPR], list[str]]:
    """Fetch the changes of the related PRs. Never raises: problems are returned as notes so the review goes on."""
    notes: list[str] = []
    refs: list[tuple[PullRequestRef, str, str, bool, str]] = []   # ref, role, via, draft, source branch
    seen: set[tuple[str, int]] = set()

    def add(ref: PullRequestRef, via: str, title_hint: str = "", draft: bool = False, source: str = "") -> None:
        r = detect_role(settings, ref.repo_name)
        if r not in REPO_ROLES:
            notes.append(f"Related pull request #{ref.number} ({ref.repo_name}) was skipped: its repository is not one of the "
                         f"configured repos (set PRR_REPO_MAP).")
            return
        key = (ref.repo_name.lower(), ref.number)
        if key in seen:
            return
        seen.add(key)
        refs.append((ref, r, via, draft, source))

    for url in manual_urls or []:
        url = url.strip()
        if not url:
            continue
        try:
            add(parse_pr_url(url, settings.github_api_url, settings.host_list("github"), settings.host_list("azure")),
                "added by hand")
        except ValueError as exc:
            notes.append(f"Related pull request not understood: {url} ({exc})")

    discover = getattr(platform, "related_candidates", None)
    if auto and settings.related_auto and discover is not None:
        try:
            cands, found_notes = discover(cs.target_branch or settings.base_branch, cs.source_branch, cs.title, cs.description,
                                          _other_repo_names(settings, role), settings.related_max)
            notes += found_notes
            for c in cands:
                ref = PullRequestRef("azure", c["repo_name"], c["number"],
                                     f"{platform.pr.org_url}/{c['project'].replace(' ', '%20')}/_git/{c['repo_name']}/pullrequest/{c['number']}",
                                     org_url=platform.pr.org_url, project=c["project"])
                add(ref, c["via"], draft=c["draft"], source=c["source_branch"])
        except Exception as exc:  # discovery is best effort
            notes.append(f"Related pull requests could not be looked up ({exc}).")
    elif auto and discover is None:
        notes.append("Related pull requests are only looked up automatically on Azure DevOps; add them by hand if needed.")

    out: list[RelatedPR] = []
    for ref, r, via, draft, source in refs[: settings.related_max]:
        try:
            changeset = get_platform(ref, settings).fetch_changeset(r)
            out.append(RelatedPR(r, ref.number, ref.repo_name, changeset.title, ref.url, via, changeset, draft,
                                 changeset.source_branch or source))
            log(f"related: #{ref.number} {ref.repo_name} ({r}) via {via}, {len(changeset.files)} file(s)")
        except Exception as exc:
            notes.append(f"Related pull request #{ref.number} ({ref.repo_name}) could not be read ({exc}).")
    return out, notes
