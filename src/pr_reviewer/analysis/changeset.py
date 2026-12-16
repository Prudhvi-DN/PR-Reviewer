"""The set of file changes under review, independent of where they came from
(a platform PR via REST, or two refs in a local git checkout)."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from functools import cached_property
from typing import Optional

from ..gitio import WORKTREE, GitRepo

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
NO_NEWLINE = "\\ No newline at end of file"


@dataclass
class FileChange:
    path: str
    status: str                      # added | modified | deleted | renamed
    old_path: Optional[str] = None
    base_content: Optional[str] = None     # at the PR's base (latest develop — PRs are raised after merging it)
    head_content: Optional[str] = None     # at the PR head
    # develop + this PR for this file when develop has moved since the PR branched (3-way / platform merge result).
    # The graph is built from this, so other people's later changes to the file are not reported as removed by the PR.
    merged_content: Optional[str] = None

    @cached_property
    def patch(self) -> str:
        """Unified diff, base → head. Lines are compared without their line endings (so a missing final newline
        never glues two lines together), and git's "\\ No newline at end of file" marker is added where it applies."""
        base, head = self.base_content or "", self.head_content or ""
        a, b = base.splitlines(), head.splitlines()
        a_nonl, b_nonl = bool(base) and not base.endswith(("\n", "\r")), bool(head) and not head.endswith(("\n", "\r"))
        out: list[str] = []
        i = j = 0
        for k, ln in enumerate(difflib.unified_diff(a, b, f"a/{self.old_path or self.path}", f"b/{self.path}",
                                                    n=3, lineterm="")):
            out.append(ln)
            if k < 2:
                continue   # ---/+++ file header
            m = _HUNK.match(ln)
            if m:
                i = int(m.group(1)) - (1 if m.group(2) != "0" else 0)
                j = int(m.group(3)) - (1 if m.group(4) != "0" else 0)
            elif ln.startswith("-"):
                i += 1
                if a_nonl and i == len(a):
                    out.append(NO_NEWLINE)
            elif ln.startswith("+"):
                j += 1
                if b_nonl and j == len(b):
                    out.append(NO_NEWLINE)
            else:
                i, j = i + 1, j + 1
                if a_nonl and b_nonl and i == len(a) and j == len(b):
                    out.append(NO_NEWLINE)
        return "\n".join(out) + "\n" if out else ""

    @cached_property
    def _diff_lines(self) -> list[tuple[str, int]]:
        """(kind, head line) for every body line of the patch: '+' added, '-' removed (head line of the next
        line), ' ' context. File headers and "no newline" markers are skipped, so a removed `-- comment` line
        (shown as `--- comment`) is still counted."""
        out: list[tuple[str, int]] = []
        cur = 0
        for k, ln in enumerate(self.patch.splitlines()):
            if k < 2 or ln.startswith("\\"):
                continue
            m = _HUNK.match(ln)
            if m:
                cur = int(m.group(3)) - (1 if m.group(4) != "0" else 0)
                continue
            if ln.startswith("+"):
                cur += 1
                out.append(("+", cur))
            elif ln.startswith("-"):
                out.append(("-", cur + 1))
            else:
                cur += 1
                out.append((" ", cur))
        return out

    @cached_property
    def added_lines(self) -> set[int]:
        """Head-side line numbers that were added or modified."""
        return {n for kind, n in self._diff_lines if kind == "+"}

    @cached_property
    def hunk_lines(self) -> set[int]:
        """Head-side lines visible in the diff (added + context) — valid inline comment anchors."""
        return {n for kind, n in self._diff_lines if kind != "-"}

    @property
    def lines_changed(self) -> int:
        return sum(1 for kind, _ in self._diff_lines if kind != " ")

    @cached_property
    def _merged_to_head(self) -> Optional[dict[int, int]]:
        """Line map merged-file → PR head file. The graph is built from `merged_content` when develop moved on, but
        the platform shows (and anchors comments on) the PR head, so finding lines must be translated back."""
        if self.merged_content is None or self.head_content is None or self.merged_content == self.head_content:
            return None
        a, b = self.merged_content.splitlines(), self.head_content.splitlines()
        out: dict[int, int] = {}
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            for k in range(i1, i2):
                if j2 > j1:   # equal / replace: same position inside the block
                    out[k + 1] = j1 + min(k - i1, j2 - j1 - 1) + 1
                else:         # only in the merged file (develop's own lines): nearest head line
                    out[k + 1] = max(1, min(j1 + 1, len(b)))
        return out

    def head_line(self, merged_line: int) -> int:
        m = self._merged_to_head
        return m.get(merged_line, merged_line) if m and merged_line else merged_line


@dataclass
class ChangeSet:
    role: str                         # which repo the PR belongs to (webapp / webapi / database)
    files: list[FileChange]
    title: str = ""
    description: str = ""
    url: str = ""
    source_branch: str = ""
    target_branch: str = ""
    head_sha: str = ""
    meta: dict = field(default_factory=dict)  # platform-specific (ids, api urls)

    def file(self, path: str) -> Optional[FileChange]:
        p = path.lstrip("/")
        return next((f for f in self.files if f.path == p), None)

    @property
    def paths(self) -> set[str]:
        return {f.path for f in self.files} | {f.old_path for f in self.files if f.old_path}

    @property
    def lines_changed(self) -> int:
        return sum(f.lines_changed for f in self.files)


def changeset_from_git(repo: GitRepo, role: str, base: str, head: str = "HEAD",
                       max_files: Optional[int] = None) -> ChangeSet:
    """Local mode: diff `head` (a ref or WORKTREE) against its merge-base with `base`. With more than `max_files`
    changed files, no content is read (meta too_large): the change is not reviewed, and reading it could exhaust memory."""
    head_ref = head
    merge_base = repo.merge_base(base, "HEAD" if head == WORKTREE else head)
    files = []
    merged_any = False
    conflicted: list[str] = []
    changed = list(repo.changed_files(merge_base, head_ref))
    if max_files is not None and len(changed) > max_files:
        return ChangeSet(role=role, files=[FileChange(path=p, status=s, old_path=o) for s, p, o in changed],
                         title=f"{head} vs {base}", source_branch=head, target_branch=base,
                         meta={"merge_base": merge_base, "too_large": True})
    for status, path, old in changed:
        base_text = None if status == "added" else repo.read_file(merge_base, old or path)
        head_text = None if status == "deleted" else repo.read_file(head_ref, path)
        merged = None
        if status == "modified" and head_text is not None and base_text is not None:
            target_text = repo.read_file(base, path)  # latest develop
            if target_text is not None and target_text != base_text and target_text != head_text:
                merged = repo.merge_text(base_text, head_text, target_text)  # None when the two sides conflict
                merged_any = merged_any or merged is not None
                if merged is None:
                    conflicted.append(path)
        files.append(FileChange(path=path, status=status, old_path=old, base_content=base_text, head_content=head_text,
                                merged_content=merged))
    head_sha = "" if head == WORKTREE else repo.rev_parse(head)
    return ChangeSet(role=role, files=files, title=f"{head} vs {base}", source_branch=head, target_branch=base,
                     head_sha=head_sha, meta={"merge_base": merge_base, "merged_with_target": merged_any,
                           "merge_conflicts": bool(conflicted), "conflicted_files": conflicted})
