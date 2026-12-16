"""Runtime configuration, read from environment variables (and a local `.env`).

Repo paths are plain env vars so the same code runs against local checkouts in
dev and against pipeline checkout folders in CI.
"""
from __future__ import annotations

import fnmatch
import re
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

def normalize_branch(branch: str) -> str:
    """'refs/heads/release/v1.34' / 'origin/release/v1.34' → 'release/v1.34'."""
    return (branch or "").strip().removeprefix("refs/heads/").removeprefix("origin/")


# The three code bases the knowledge graph spans.
WEBAPP = "webapp"      # Angular
WEBAPI = "webapi"      # .NET Web API
DATABASE = "database"  # SQL scripts
DEVDB = "devdb"        # live dev SQL Server (structure only)
REPO_ROLES = (WEBAPP, WEBAPI, DATABASE)

SEVERITIES = ("critical", "high", "medium", "low", "info")
FAIL_ON_LEVELS = ("critical", "high", "medium", "low", "none")


class Settings(BaseSettings):
    # env_ignore_empty: `PRR_STRICT=` (empty, e.g. an unset pipeline variable) means "use the default", not a parse error.
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True)

    # ── repos ──
    webapp_path: Optional[Path] = Field(None, alias="PRR_WEBAPP_PATH")
    webapi_path: Optional[Path] = Field(None, alias="PRR_WEBAPI_PATH")
    database_path: Optional[Path] = Field(None, alias="PRR_DATABASE_PATH")
    # The default baseline (`prr index`, `prr audit`, local reviews). A pull request is always reviewed against the
    # branch it targets: develop, release/latest, release/v1.34, … (see target_branches).
    base_branch: str = Field("develop", alias="PRR_BASE_BRANCH")
    # Target branches whose pull requests are reviewed, comma-separated glob patterns; "*" = every branch.
    target_branches: str = Field("develop,release/*,hotfix/*", alias="PRR_TARGET_BRANCHES")
    # Git ref the baseline graph is built from. Empty → origin/<base_branch>,
    # falling back to <base_branch>. "WORKTREE" reads files straight from disk.
    base_ref: str = Field("", alias="PRR_BASE_REF")
    # Optional explicit mapping of remote repo names → roles, e.g.
    # "webapp=Shop.Web,webapi=Shop.Api,database=Shop.Db". Normally auto-detected
    # from each checkout's `origin` remote.
    repo_map: str = Field("", alias="PRR_REPO_MAP")

    # ── storage ──
    graph_path: Path = Field(Path(".prr/graph.db"), alias="PRR_GRAPH_PATH")

    # ── dev database (structure only, optional) ──
    dev_db_connection: str = Field("", alias="PRR_DEV_DB_CONNECTION")

    # ── LLM ──
    openai_api_key: str = Field("", alias="OPENAI_API_KEY")
    openai_model: str = Field("", alias="PRR_OPENAI_MODEL")
    openai_base_url: str = Field("", alias="PRR_OPENAI_BASE_URL")
    llm_max_context_chars: int = Field(60_000, alias="PRR_LLM_MAX_CONTEXT_CHARS")
    # Folder of team rules for the AI review (common.md, webapp.md, webapi.md, database.md). Empty: the review-rules
    # folder of this project. A repo can add its own in .prr/review-rules.md (read from the baseline).
    review_rules: str = Field("", alias="PRR_REVIEW_RULES")
    # Authorization / authentication advice from the AI review is dropped unless this is true (it cannot be tested here).
    llm_report_authz: bool = Field(False, alias="PRR_LLM_REPORT_AUTHZ")

    # ── platforms ──
    azure_devops_token: str = Field("", alias="AZURE_DEVOPS_TOKEN")
    system_access_token: str = Field("", alias="SYSTEM_ACCESSTOKEN")  # Azure Pipelines
    github_token: str = Field("", alias="GITHUB_TOKEN")
    github_api_url: str = Field("https://api.github.com", alias="GITHUB_API_URL")
    # Token used only to fetch the base branch when the repo's own git credentials
    # don't work (e.g. inside Docker). Defaults to the platform token for the remote.
    git_fetch_token: str = Field("", alias="PRR_GIT_FETCH_TOKEN")
    # Skip fetching the base branch before indexing/reviewing (results may be stale).
    offline: bool = Field(False, alias="PRR_OFFLINE")

    # ── review behaviour ──
    inline_min_severity: str = Field("high", alias="PRR_INLINE_MIN_SEVERITY")
    fail_on: str = Field("high", alias="PRR_FAIL_ON")  # severity/risk level that fails the PR status
    impact_max_depth: int = Field(6, alias="PRR_IMPACT_MAX_DEPTH")
    # How the database repo is organised, which decides the order SQL files are replayed into the schema:
    # auto (default: detected from the folder layout), path (plain path order), ssdt (Tables/, Views/, Stored Procedures/… are the truth and replayed last),
    # migrations (versioned scripts V1__x.sql / 0042_x.sql replayed in version order after everything else).
    sql_layout: str = Field("auto", alias="PRR_SQL_LAYOUT")
    history_days: int = Field(180, alias="PRR_HISTORY_DAYS")
    # Related pull requests of the same feature (other repos / other tasks of the same PBI) applied to the baseline.
    related_auto: bool = Field(True, alias="PRR_RELATED_AUTO")
    related_max: int = Field(8, alias="PRR_RELATED_MAX")
    # After posting a review, re-review the related open PRs too (one level, with --post only): their comment and
    # pr-reviewer/risk status are refreshed with this PR's latest changes. Approvals/votes are never touched.
    rerun_related: bool = Field(True, alias="PRR_RERUN_RELATED")
    # A pull request bigger than this is not reviewed (usually a PR into the wrong target branch, e.g. a develop-based
    # branch into release/*); reviewing it would take very long and could run the agent out of memory.
    max_changed_files: int = Field(1500, alias="PRR_MAX_CHANGED_FILES")
    max_changed_lines: int = Field(300_000, alias="PRR_MAX_CHANGED_LINES")

    def too_large(self, cs) -> str:
        """Why this change is too large to review, or "". Over the file limit the platform has not even downloaded the
        files (meta too_large). The line count is only computed exactly when a cheap upper bound is in doubt, since
        diffing a huge change is itself what exhausts memory."""
        files = len(cs.files)
        lines = None
        if not cs.meta.get("too_large") and files <= self.max_changed_files:
            bound = sum((f.base_content or "").count("\n") + (f.head_content or "").count("\n") + 1 for f in cs.files)
            if bound <= self.max_changed_lines:
                return ""
            lines = cs.lines_changed if bound <= 3 * self.max_changed_lines else bound
            if lines <= self.max_changed_lines:
                return ""
        size = f"{files:,} files" + (f", about {lines:,} changed lines" if lines is not None else "")
        return (f"Not reviewed: this change is too large ({size}; limits PRR_MAX_CHANGED_FILES={self.max_changed_files:,}, "
                f"PRR_MAX_CHANGED_LINES={self.max_changed_lines:,}). Check that it targets the right branch "
                f"({normalize_branch(cs.target_branch) or self.base_branch}).")
    # Tool failures (network, API, parsing) never fail the build unless this is set.
    strict: bool = Field(False, alias="PRR_STRICT")

    # Extra hosts that get the GitHub / Azure DevOps token (GitHub Enterprise, Azure DevOps Server), comma-separated.
    # github.com, the host of GITHUB_API_URL, dev.azure.com and *.visualstudio.com are always allowed.
    github_hosts: str = Field("", alias="PRR_GITHUB_HOSTS")
    azure_hosts: str = Field("", alias="PRR_AZURE_HOSTS")

    @field_validator("fail_on", mode="before")
    @classmethod
    def _check_fail_on(cls, v):
        v = str(v or "critical").strip().lower()
        if v not in FAIL_ON_LEVELS:
            raise ValueError(f"PRR_FAIL_ON must be one of {', '.join(FAIL_ON_LEVELS)} (got {v!r})")
        return v

    @field_validator("inline_min_severity", mode="before")
    @classmethod
    def _check_inline(cls, v):
        v = str(v or "high").strip().lower()
        if v not in SEVERITIES:
            raise ValueError(f"PRR_INLINE_MIN_SEVERITY must be one of {', '.join(SEVERITIES)} (got {v!r})")
        return v

    def ai_missing(self) -> str:
        """Why the AI review can't run, or "". The AI review is mandatory: a review never runs without it."""
        missing = [n for n, v in (("OPENAI_API_KEY", self.openai_api_key), ("PRR_OPENAI_MODEL", self.openai_model)) if not v]
        return (f"The AI review is required but not configured: set {' and '.join(missing)}." if missing else "")

    def host_list(self, which: str) -> list[str]:
        raw = self.github_hosts if which == "github" else self.azure_hosts
        return [h.strip().lower() for h in raw.split(",") if h.strip()]

    @model_validator(mode="before")
    @classmethod
    def _drop_unexpanded_pipeline_vars(cls, data):
        # Azure Pipelines passes undefined variables through literally as "$(NAME)".
        # Drop them so the field default applies.
        if isinstance(data, dict):
            return {k: v for k, v in data.items()
                    if not (isinstance(v, str) and re.fullmatch(r"\$\([\w.]+\)", v.strip()))}
        return data

    def reviews_branch(self, branch: str) -> bool:
        """Whether pull requests into `branch` are reviewed (PRR_TARGET_BRANCHES)."""
        name = normalize_branch(branch)
        pats = [p.strip() for p in self.target_branches.split(",") if p.strip()] or ["*"]
        return any(fnmatch.fnmatchcase(name.lower(), p.lower()) for p in pats)

    def for_branch(self, branch: str) -> "Settings":
        """These settings with `branch` as the baseline: a pull request into release/v1.34 is compared with
        release/v1.34 in every repo. Each branch has its own graph cache next to the default one; the dev database
        snapshot (which mirrors develop) and PRR_BASE_REF apply to the default branch only."""
        name = normalize_branch(branch)
        if not name or name == self.base_branch:
            return self
        slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
        return self.model_copy(update={
            "base_branch": name,
            "base_ref": self.base_ref if self.base_ref == "WORKTREE" else "",
            "graph_path": self.graph_path.parent / f"{self.graph_path.stem}-{slug}{self.graph_path.suffix or '.db'}",
            "dev_db_connection": "",
        })

    def repo_path(self, role: str) -> Optional[Path]:
        return {WEBAPP: self.webapp_path, WEBAPI: self.webapi_path, DATABASE: self.database_path}.get(role)

    def configured_roles(self) -> list[str]:
        return [r for r in REPO_ROLES if self.repo_path(r)]

    def explicit_repo_map(self) -> dict[str, str]:
        """remote repo name (lowercase) → role"""
        out: dict[str, str] = {}
        for part in filter(None, (p.strip() for p in self.repo_map.split(","))):
            role, _, name = part.partition("=")
            if role.strip() in REPO_ROLES and name.strip():
                out[name.strip().lower()] = role.strip()
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()


def severity_rank(sev: str) -> int:
    """critical=0 … info=4; unknown sorts last."""
    return SEVERITIES.index(sev) if sev in SEVERITIES else len(SEVERITIES)
