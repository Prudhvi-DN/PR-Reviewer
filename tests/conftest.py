"""Three throw-away repos built from tests/fixtures/sample, each with a bare `origin`
so tests can simulate teammates merging to develop after a PR branched."""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from pr_reviewer.analysis.changeset import changeset_from_git
from pr_reviewer.analysis.engine import review
from pr_reviewer.builder import sync_baseline
from pr_reviewer.config import Settings
from pr_reviewer.gitio import GitRepo
from pr_reviewer.related import RelatedPR

FIXTURES = Path(__file__).parent / "fixtures" / "sample"
ROLES = ("webapp", "webapi", "database")


def git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def _write(root: Path, files: dict[str, str | None]) -> None:
    for rel, content in files.items():
        target = root / rel
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)


@dataclass
class Workspace:
    root: Path
    settings: Settings

    def repo(self, role: str) -> Path:
        return self.root / role

    def change(self, role: str, files: dict[str, str | None], branch: str = "feature") -> None:
        """Commit `files` (path → content, None = delete) on a feature branch off the local develop."""
        path = self.repo(role)
        git(path, "checkout", "-q", "-B", branch, "develop")
        _write(path, files)
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "feature change")

    def merge_to_develop_remotely(self, role: str, files: dict[str, str | None]) -> None:
        """A teammate merges to develop on the remote; the local clone doesn't know yet."""
        other = self.root / "teammate" / role
        if not other.exists():
            git(self.root, "clone", "-q", str(self.root / "origin" / f"{role}.git"), str(other))
        git(other, "pull", "-q", "origin", "develop")
        _write(other, files)
        git(other, "add", "-A")
        git(other, "commit", "-q", "-m", "teammate change")
        git(other, "push", "-q", "origin", "develop")

    def edit(self, role: str, rel: str, old: str, new: str) -> str:
        text = (self.repo(role) / rel).read_text()
        assert old in text, f"{old!r} not in {rel}"
        return text.replace(old, new)

    def changeset(self, role: str, branch: str = "feature"):
        return changeset_from_git(GitRepo(self.repo(role)), role, "origin/develop", branch)

    def related(self, role: str, number: int = 101, branch: str = "feature") -> RelatedPR:
        """The PR of another layer (already committed with ws.change) as a related PR."""
        cs = self.changeset(role, branch)
        return RelatedPR(role, number, f"Shop.{role}", f"{role} change", f"https://example/pr/{number}", "linked work item", cs)

    def review(self, role: str, branch: str = "feature", related: list | None = None):
        """Same order as the CLI: fetch latest develop → refresh graph → review."""
        sync_baseline(self.settings)
        cs = self.changeset(role, branch)
        return review(self.settings, cs, use_llm=False, related=related)


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    for role in ROLES:
        seed = tmp_path / "seed" / role
        shutil.copytree(FIXTURES / role, seed)
        git(seed, "init", "-q", "-b", "develop")
        git(seed, "add", "-A")
        git(seed, "commit", "-q", "-m", "initial")
        git(tmp_path, "clone", "-q", "--bare", str(seed), str(tmp_path / "origin" / f"{role}.git"))
        git(tmp_path, "clone", "-q", str(tmp_path / "origin" / f"{role}.git"), str(tmp_path / role))
    settings = Settings(
        _env_file=None,
        PRR_WEBAPP_PATH=str(tmp_path / "webapp"),
        PRR_WEBAPI_PATH=str(tmp_path / "webapi"),
        PRR_DATABASE_PATH=str(tmp_path / "database"),
        PRR_GRAPH_PATH=str(tmp_path / "graph.db"),
    )
    report = sync_baseline(settings)
    assert not report.errors, report.errors
    return Workspace(tmp_path, settings)
