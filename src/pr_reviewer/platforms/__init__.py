"""Git hosting platforms: parse PR URLs, fetch changes, post review comments."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

from ..config import Settings, normalize_branch
from ..gitio import GitRepo


# Inline comments carry `<!-- prr:finding:<fingerprint> -->` so later runs can recognise (and close) them.
FINGERPRINT = re.compile(r"prr:finding:([0-9a-f]+)")

# Files that are never indexed or scanned for secrets, so their content is not downloaded.
_BINARY_EXT = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svgz", ".pdf", ".zip", ".gz", ".7z", ".rar",
               ".dll", ".exe", ".pdb", ".nupkg", ".snk", ".pfx", ".woff", ".woff2", ".ttf", ".eot", ".otf", ".mp3",
               ".mp4", ".mov", ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".bacpac", ".dacpac", ".bak", ".mdf", ".ldf")
_GENERATED = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "packages.lock.json")


def is_binary_path(path: str) -> bool:
    p = path.lower()
    return p.endswith(_BINARY_EXT) or p.rsplit("/", 1)[-1] in _GENERATED


@dataclass
class PullRequestRef:
    platform: str          # github | azure
    repo_name: str
    number: int
    url: str
    # github
    owner: str = ""
    api_url: str = ""
    web_url: str = ""
    # azure
    org_url: str = ""      # https://dev.azure.com/org  or  https://org.visualstudio.com
    project: str = ""


def _norm_host(h: str) -> str:
    return (h or "").strip().lower().rstrip(".")


def _hosts(explicit, env: str) -> set[str]:
    if explicit is None:
        explicit = os.environ.get(env, "").split(",")
    # An undefined Azure Pipelines variable arrives as the literal "$(NAME)": not a host.
    return {_norm_host(h) for h in explicit if h and h.strip() and not h.strip().startswith("$(")}


# An ASCII DNS name or IPv4 address; anything else (IDN, percent-escapes, brackets, `\`) is refused.
_HOSTNAME = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_VS_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.visualstudio\.com$")


def _split_url(url: str):
    """(scheme, host, origin, path) of a PR URL, or ValueError. Host membership is decided only from the parsed,
    normalised host name: userinfo, backslashes, non-ASCII, bad ports and anything that is not a plain DNS name or IPv4
    address are refused, and the origin the token is sent to is rebuilt from the validated host (never from raw text)."""
    u = url.strip()
    if "\\" in u or any(ord(c) < 0x20 or ord(c) == 0x7f for c in u):
        raise ValueError(f"Unrecognised PR URL: {url}")
    try:
        parts = urlsplit(u)
    except ValueError:
        raise ValueError(f"Unrecognised PR URL: {url}") from None
    if parts.scheme.lower() not in ("http", "https") or "@" in parts.netloc or not parts.hostname:
        raise ValueError(f"Unrecognised PR URL: {url}")
    host = _norm_host(parts.hostname)
    if not _HOSTNAME.match(host):
        raise ValueError(f"Unrecognised PR URL: {url}")
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"Unrecognised PR URL: {url}") from None
    scheme = parts.scheme.lower()
    origin = f"{scheme}://{host}" + (f":{port}" if port is not None else "")
    return scheme, host, origin, parts.path.rstrip("/")


def parse_pr_url(url: str, github_api: str = "https://api.github.com", github_hosts=None,
                 azure_hosts=None) -> PullRequestRef:
    """Parse a PR URL. The platform token is only ever sent to a known host: GitHub is github.com or the host of
    GITHUB_API_URL (or PRR_GITHUB_HOSTS); Azure DevOps is dev.azure.com / *.visualstudio.com (or PRR_AZURE_HOSTS, for
    Azure DevOps Server). Any other host is refused instead of receiving a token. `github_hosts` / `azure_hosts`
    default to the environment variables."""
    _scheme, host, origin, path = _split_url(url)
    m = None
    if host == "dev.azure.com":
        m = re.match(r"^(/[^/]+)/([^/]+)/_git/([^/]+)/pullrequest/(\d+)(?:/.*)?$", path, re.I)
    elif _VS_HOST.match(host):
        m = re.match(r"^((?:/DefaultCollection)?)/([^/]+)/_git/([^/]+)/pullrequest/(\d+)(?:/.*)?$", path, re.I)
    elif host in _hosts(azure_hosts, "PRR_AZURE_HOSTS"):
        m = re.match(r"^((?:/[^/]+)*?)/([^/]+)/_git/([^/]+)/pullrequest/(\d+)(?:/.*)?$", path, re.I)
    if m:
        return PullRequestRef("azure", unquote(m.group(3)), int(m.group(4)), url,
                              org_url=origin + m.group(1), project=unquote(m.group(2)))
    m = re.match(r"^/([^/]+)/([^/]+)/pull/(\d+)(?:/.*)?$", path)
    if m:
        try:
            api_host = _norm_host(urlsplit(github_api).hostname or "")
        except ValueError:
            api_host = ""
        allowed = {"github.com", "www.github.com"} | _hosts(github_hosts, "PRR_GITHUB_HOSTS")
        if api_host and api_host != "api.github.com":
            allowed.add(api_host)
        if host not in allowed:
            raise ValueError(f"Refusing to use the GitHub token with '{host}': it is not github.com or the host of "
                             f"GITHUB_API_URL. Add it to PRR_GITHUB_HOSTS if it is your GitHub Enterprise server.")
        if host in ("github.com", "www.github.com"):
            api = github_api if api_host in ("api.github.com", "") else "https://api.github.com"
        elif host == api_host:
            api = github_api
        else:
            api = f"{origin}/api/v3"
        return PullRequestRef("github", m.group(2), int(m.group(3)), url, owner=m.group(1), api_url=api, web_url=origin)
    if "/_git/" in path and "/pullrequest/" in path.lower():
        raise ValueError(f"Refusing to use the Azure DevOps token with '{host}': it is not dev.azure.com or "
                         f"*.visualstudio.com. Add it to PRR_AZURE_HOSTS if it is your Azure DevOps Server.")
    raise ValueError(f"Unrecognised PR URL: {url}\nExpected GitHub (.../owner/repo/pull/N) or Azure DevOps "
                     f"(https://dev.azure.com/org/project/_git/repo/pullrequest/N).")


def _error_consequence(blocking: bool) -> str:
    """Last line of the "review not completed" comment; it must match the pipeline result (PRR_STRICT)."""
    if blocking:
        return ("The review check failed (PRR_STRICT is on), so the pipeline failed and this pull request is blocked "
                "until the review is re-run successfully.")
    return "The pull request is not blocked by this. Re-run the review once the problem is fixed."


def ci_build_url() -> str:
    """Link to the running pipeline (status targetUrl), from the CI environment; "" outside CI."""
    env = os.environ
    coll, proj, build = (env.get("SYSTEM_TEAMFOUNDATIONCOLLECTIONURI", ""), env.get("SYSTEM_TEAMPROJECT", ""),
                         env.get("BUILD_BUILDID", ""))
    if coll and proj and build:
        return f"{coll.rstrip('/')}/{quote(proj)}/_build/results?buildId={build}"
    server, repo, run = env.get("GITHUB_SERVER_URL", ""), env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    if server and repo and run:
        return f"{server.rstrip('/')}/{repo}/actions/runs/{run}"
    return ""


def _repo_name_from_remote(remote: str) -> str:
    name = remote.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return unquote(name.removesuffix(".git")).lower()


def detect_role(settings: Settings, repo_name: str) -> Optional[str]:
    """Which configured repo (webapp/webapi/database) a PR belongs to."""
    explicit = settings.explicit_repo_map()
    if repo_name.lower() in explicit:
        return explicit[repo_name.lower()]
    for role in settings.configured_roles():
        repo = GitRepo(settings.repo_path(role))
        if repo.is_repo() and _repo_name_from_remote(repo.remote_url()) == repo_name.lower():
            return role
    return None


def web_link_factory(settings: Settings, pr: Optional[PullRequestRef], pr_role: str, head_sha: str):
    """(repo, file, line) → browser URL, using each checkout's origin remote."""
    remotes: dict[str, str] = {}
    for role in settings.configured_roles():
        repo = GitRepo(settings.repo_path(role))
        if repo.is_repo():
            remotes[role] = repo.remote_url()

    def link(repo: str, file: str, line: int) -> Optional[str]:
        if not file or file.startswith("__"):
            return None
        ref = head_sha if (repo == pr_role and head_sha) else settings.base_branch  # changed files live on the branch
        remote = remotes.get(repo, "")
        m = re.match(r"^(?:https://(?:[^@/]+@)?|git@)(github\.com|[^/:]+)[/:]([^/]+)/([^/]+?)(?:\.git)?$", remote)
        if m and "azure" not in remote and "visualstudio" not in remote:
            return f"https://{m.group(1)}/{m.group(2)}/{m.group(3)}/blob/{ref}/{quote(file)}" + (f"#L{line}" if line else "")
        m = re.match(r"^https://(?:[^@/]+@)?dev\.azure\.com/([^/]+)/([^/]+)/_git/([^/]+)$", remote) or \
            re.match(r"^git@ssh\.dev\.azure\.com:v3/([^/]+)/([^/]+)/([^/]+)$", remote)
        if m:
            version = f"GC{ref}" if ref == head_sha else f"GB{ref}"
            url = f"https://dev.azure.com/{m.group(1)}/{m.group(2)}/_git/{m.group(3)}?path=/{quote(file)}&version={version}"
            return url + (f"&line={line}&lineEnd={line}&lineStartColumn=1&lineEndColumn=200" if line else "")
        return None

    return link


def get_platform(pr: PullRequestRef, settings: Settings):
    if pr.platform == "github":
        from .github import GitHubPlatform

        return GitHubPlatform(pr, settings)
    from .azure_devops import AzureDevOpsPlatform

    return AzureDevOpsPlatform(pr, settings)


def out_of_scope(settings: Settings, target_branch: str) -> Optional[str]:
    """Why a PR is not reviewed, or None. A PR is reviewed against the branch it targets (develop, release/latest,
    release/v1.34, …), for every target branch that matches PRR_TARGET_BRANCHES."""
    target = normalize_branch(target_branch)
    if target and not settings.reviews_branch(target):
        return (f"Skipped: this pull request targets '{target}', which is not in PRR_TARGET_BRANCHES "
                f"({settings.target_branches}).")
    return None
