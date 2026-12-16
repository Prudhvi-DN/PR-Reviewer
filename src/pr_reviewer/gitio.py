"""Thin wrapper around the git CLI.

Everything the reviewer reads from a repo goes through here, so the baseline
can be taken from a git ref (normally origin/develop) regardless of what branch
is checked out locally, or straight from the working tree ("WORKTREE").
The only write is `fetch_branch`, which updates remote-tracking refs and
objects; the working tree and local branches are never touched.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

WORKTREE = "WORKTREE"


def decode_text(data: bytes) -> str:
    """Decode file bytes to text. SQL Server tooling often saves UTF-16 (with a byte-order mark); reading that as UTF-8
    gives an empty-looking file, so detect it. A UTF-8 mark is dropped. Anything else is UTF-8 with replacement."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", errors="replace")
    # UTF-16 without a mark: ASCII-range text has a zero byte in every other position
    sample = data[:400]
    if len(sample) >= 4 and sample.count(0) * 3 >= len(sample):
        even, odd = sample[0::2].count(0), sample[1::2].count(0)
        if odd > even * 4:
            return data.decode("utf-16-le", errors="replace")
        if even > odd * 4:
            return data.decode("utf-16-be", errors="replace")
    return data.decode("utf-8", errors="replace")


class GitError(RuntimeError):
    pass


class MissingBranchError(GitError):
    """The remote has no such branch (as opposed to an access or network problem)."""


def check_ref(ref: str) -> str:
    """A ref or revision given by a user (UI, --head, --base). Anything git could read as an option (`-x`, `--output=…`)
    or that is not a single token is refused, so it can never inject options into a git command line."""
    if ref == WORKTREE:
        return ref
    if not ref or ref.startswith("-") or any(c.isspace() or c == "\0" for c in ref):
        raise GitError(f"Invalid git ref: {ref!r}")
    return ref


@dataclass
class TreeEntry:
    path: str
    sha: str  # blob sha (or content hash for WORKTREE)


class GitRepo:
    def __init__(self, path: Path):
        self.path = Path(path)

    # ── low level ──
    def _run(self, *args: str, input: Optional[bytes] = None, check: bool = True) -> bytes:
        proc = subprocess.run(
            ["git", "-C", str(self.path), *args], input=input, capture_output=True
        )
        if check and proc.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {proc.stderr.decode(errors='replace').strip()}")
        return proc.stdout

    def is_repo(self) -> bool:
        try:
            return self._run("rev-parse", "--is-inside-work-tree").strip() == b"true"
        except (GitError, FileNotFoundError):
            return False

    def ref_exists(self, ref: str) -> bool:
        if not ref or ref.startswith("-"):
            return False
        return subprocess.run(
            ["git", "-C", str(self.path), "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
        ).returncode == 0

    def resolve_base_ref(self, configured: str, branch: str) -> str:
        """Pick the ref the baseline is read from."""
        if configured == WORKTREE:
            return WORKTREE
        candidates = [configured] if configured else [f"origin/{branch}", branch]
        for ref in candidates:
            if ref and self.ref_exists(ref):
                return ref
        raise GitError(
            f"{self.path}: none of {candidates} exist. Fetch the base branch "
            f"(git fetch origin {branch}) or set PRR_BASE_REF."
        )

    def rev_parse(self, ref: str) -> str:
        if ref == WORKTREE:
            return WORKTREE
        return self._run("rev-parse", check_ref(ref)).decode().strip()

    def merge_base(self, a: str, b: str) -> str:
        return self._run("merge-base", check_ref(a), check_ref(b)).decode().strip()

    # ── trees and blobs ──
    def list_files(self, ref: str) -> list[TreeEntry]:
        if ref == WORKTREE:
            out = self._run("ls-files", "-s", "--cached", "--others", "--exclude-standard", check=False)
            entries = []
            # ls-files -s prints "mode sha stage\tpath" for tracked files; untracked files
            # appear without the prefix. Hash worktree content so edits invalidate the cache.
            paths = []
            for line in out.decode(errors="replace").splitlines():
                paths.append(line.split("\t", 1)[1] if "\t" in line else line)
            for p in sorted(set(paths)):
                full = self.path / p
                if full.is_file():
                    entries.append(TreeEntry(p, _hash_file(full)))
            return entries
        out = self._run("ls-tree", "-r", "--full-tree", check_ref(ref))
        entries = []
        for line in out.decode(errors="replace").splitlines():
            meta, _, path = line.partition("\t")
            parts = meta.split()
            if len(parts) == 3 and parts[1] == "blob":
                entries.append(TreeEntry(path, parts[2]))
        return entries

    def read_file(self, ref: str, path: str) -> Optional[str]:
        if ref == WORKTREE:
            full = self.path / path
            return decode_text(full.read_bytes()) if full.is_file() else None
        proc = subprocess.run(
            ["git", "-C", str(self.path), "show", f"{check_ref(ref)}:{path}"], capture_output=True
        )
        if proc.returncode != 0:
            return None
        return decode_text(proc.stdout)

    def merge_text(self, base: str, ours: str, theirs: str) -> Optional[str]:
        """Three-way merge of file contents (as `git merge-file`); None when the changes conflict."""
        with tempfile.TemporaryDirectory() as d:
            files = []
            for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
                f = Path(d) / name
                f.write_text(text, encoding="utf-8")
                files.append(str(f))
            proc = subprocess.run(["git", "merge-file", "-p", *files], capture_output=True)
            return proc.stdout.decode("utf-8", errors="replace") if proc.returncode == 0 else None

    def read_blobs(self, shas: Iterable[str]) -> dict[str, str]:
        """Batch-read blob contents by sha (one git process for the whole set)."""
        shas = list(dict.fromkeys(shas))
        if not shas:
            return {}
        out = self._run("cat-file", "--batch", input=("\n".join(shas) + "\n").encode())
        result: dict[str, str] = {}
        pos = 0
        for sha in shas:
            nl = out.index(b"\n", pos)
            header = out[pos:nl].decode().split()
            pos = nl + 1
            if len(header) < 3 or header[1] == "missing":
                continue
            size = int(header[2])
            result[sha] = decode_text(out[pos : pos + size])
            pos += size + 1  # trailing newline
        return result

    # ── diffs and history ──
    def changed_files(self, base: str, head: str) -> list[tuple[str, str, Optional[str]]]:
        """[(status, path, old_path)] between two refs (head may be WORKTREE)."""
        args = ["diff", "--name-status", "-M", check_ref(base)] + ([] if head == WORKTREE else [check_ref(head)]) + ["--"]
        out = self._run(*args)
        result = []
        for line in out.decode(errors="replace").splitlines():
            parts = line.split("\t")
            code = parts[0][0]
            if code == "R" and len(parts) == 3:
                result.append(("renamed", parts[2], parts[1]))
            elif code in "AMD" and len(parts) >= 2:
                result.append(({"A": "added", "M": "modified", "D": "deleted"}[code], parts[1], None))
        if head == WORKTREE:
            untracked = self._run("ls-files", "--others", "--exclude-standard").decode().splitlines()
            result.extend(("added", p, None) for p in untracked if p)
        return result

    def commit_subjects(self, path: str, since_days: int, ref: str = "HEAD") -> list[str]:
        ref_args = [] if ref == WORKTREE else [check_ref(ref)]
        out = self._run(
            "log", *ref_args, f"--since={since_days}.days", "--format=%s", "--", path, check=False
        )
        return [s for s in out.decode(errors="replace").splitlines() if s]

    def remote_url(self, name: str = "origin") -> str:
        return self._run("remote", "get-url", name, check=False).decode().strip()

    def fetch_branch(self, branch: str, auth_header: Optional[str] = None, timeout: int = 180) -> str:
        """Update refs/remotes/origin/<branch> from the remote; returns the fetched commit.

        Tries the repo's own credentials first (host credential helper / SSH keys / CI
        persisted credentials). If that fails and `auth_header` is given (built from the
        platform token), retries over HTTPS with that header, which also works inside a
        container without SSH keys. The token goes through env config, not argv.
        """
        remote = self.remote_url()
        if not remote:
            raise GitError(f"{self.path}: no 'origin' remote to fetch {branch} from")
        refspec = f"+refs/heads/{branch}:refs/remotes/origin/{branch}"
        ssh = "ssh -o BatchMode=yes -o ConnectTimeout=20 -o StrictHostKeyChecking=accept-new"
        if not os.path.isdir(os.path.expanduser("~/.ssh")):  # e.g. in the container: keep host keys in /tmp
            ssh += " -o UserKnownHostsFile=/tmp/prr_known_hosts"
        base_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", ssh)}
        attempts = [("origin", base_env)]
        if auth_header:
            # An empty extraHeader first resets headers persisted in the repo config.
            attempts.append((https_url(remote) or remote, {**base_env, "GIT_CONFIG_COUNT": "2",
                             "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": "",
                             "GIT_CONFIG_KEY_1": "http.extraHeader", "GIT_CONFIG_VALUE_1": auth_header}))
        errors = []
        for target, env in attempts:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(self.path), "-c", "credential.interactive=never", "fetch", "--quiet",
                     "--no-tags", target, refspec], capture_output=True, timeout=timeout, env=env)
            except subprocess.TimeoutExpired:
                errors.append(f"timed out after {timeout}s")
                continue
            if proc.returncode == 0:
                return self.rev_parse(f"refs/remotes/origin/{branch}")
            lines = proc.stderr.decode(errors="replace").strip().splitlines()
            fatal = [ln for ln in lines if ln.startswith(("fatal:", "error:", "remote:"))]
            errors.append((fatal or lines or ["fetch failed"])[0])
        if any("couldn't find remote ref" in e or "could not find remote ref" in e for e in errors):
            raise MissingBranchError(f"{self.path}: origin has no branch '{branch}'")
        raise GitError(f"{self.path}: could not fetch '{branch}' from origin ({'; '.join(errors)})")

    def commits_between(self, a: str, b: str) -> int:
        out = self._run("rev-list", "--count", f"{check_ref(a)}..{check_ref(b)}", "--", check=False).decode().strip()
        return int(out) if out.isdigit() else 0


def https_url(remote: str) -> Optional[str]:
    """SSH remote → HTTPS equivalent (Azure DevOps and GitHub); HTTPS remotes are returned as-is."""
    if remote.startswith("https://"):
        return re.sub(r"^https://[^@/]+@", "https://", remote)  # drop embedded user
    m = re.match(r"^git@ssh\.dev\.azure\.com:v3/([^/]+)/([^/]+)/([^/]+)$", remote)
    if m:
        return f"https://dev.azure.com/{m.group(1)}/{m.group(2)}/_git/{m.group(3)}"
    m = re.match(r"^(?:ssh://)?git@([^:/]+)[:/](.+?)(?:\.git)?$", remote)
    if m:
        return f"https://{m.group(1)}/{m.group(2)}.git"
    return None


def _hash_file(path: Path) -> str:
    import hashlib

    return hashlib.sha1(path.read_bytes()).hexdigest()
