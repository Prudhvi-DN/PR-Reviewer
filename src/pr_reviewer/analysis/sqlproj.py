"""New database objects that the SSDT project file does not list.

An old-style SSDT project (`.sqlproj` with explicit `<Build Include="…"/>` items, like OneView's) only compiles and
deploys the files it names. A PR that adds `Tables/X.sql` or `Stored Procedures/[App].[Y].sql` without adding it to
the project passes code review and builds, but the object is never deployed: everything that calls it fails in
production. SDK-style projects (no Build items, files picked up by wildcard) are not affected.
"""
from __future__ import annotations

import posixpath
import re
from typing import Optional

from ..config import DATABASE, Settings
from ..gitio import GitRepo
from .changeset import ChangeSet
from .rules import Finding


def _project(settings: Settings, cs: ChangeSet, baseline: dict) -> tuple[Optional[str], Optional[str]]:
    """(path, text) of the database project: the PR's version when the PR changes it, else the baseline's."""
    changed = [f for f in cs.files if f.path.lower().endswith(".sqlproj") and f.head_content is not None]
    if changed:
        f = min(changed, key=lambda x: x.path.count("/"))
        return f.path, f.head_content
    path = settings.repo_path(DATABASE)
    if not path:
        return None, None
    repo = GitRepo(path)
    ref = (baseline.get(DATABASE) or {}).get("ref") or "HEAD"
    try:
        projects = [e.path for e in repo.list_files(ref) if e.path.lower().endswith(".sqlproj")]
    except Exception:  # noqa: BLE001 - no project to check against
        return None, None
    if not projects:
        return None, None
    proj = min(projects, key=lambda p: p.count("/"))
    return proj, repo.read_file(ref, proj)


def sqlproj_gaps(settings: Settings, cs: ChangeSet, baseline: dict) -> list[Finding]:
    from ..builder import is_ssdt_definition

    if cs.role != DATABASE:
        return []
    added = [f for f in cs.files if f.status in ("added", "renamed") and f.path.lower().endswith(".sql")
             and is_ssdt_definition(f.path)]
    if not added:
        return []
    proj_path, text = _project(settings, cs, baseline)
    if not text or "<Build Include" not in text:
        return []   # SDK-style project: files are included by wildcard
    listed = {m.group(1).replace("\\", "/").lower()
              for m in re.finditer(r'<Build\s+Include="([^"]+)"', text)}
    base_dir = posixpath.dirname(proj_path)
    out = []
    for f in added:
        rel = posixpath.relpath(f.path, base_dir) if base_dir else f.path
        if rel.lower() in listed:
            continue
        proj_name = posixpath.basename(proj_path)
        out.append(Finding(
            "sqlproj-missing", "high", f"`{f.path}` is not in {proj_name}, so it is never deployed",
            f"The database project `{proj_name}` lists every object it builds as a `<Build Include=\"…\"/>` item, and "
            f"`{f.path}` is not among them. The project still builds, but this object is left out of the .dacpac and "
            f"is never created by a deployment, so whatever calls it fails in production.",
            DATABASE, f.path, 1, category="migration-risk",
            impact="Everything that uses this object (Web API calls, other procedures) fails once deployed: the "
                   "object does not exist in the target database.",
            resolution=f"`{proj_name}` contains `<Build Include=\"{rel.replace('/', chr(92))}\" />`, in the same "
                       f"commit as the new file."))
    return out
