"""`prr` command line.

  prr review <pr-url> [--post]      fetch latest develop, refresh the graph, review the PR
  prr review-local --repo webapi    the same for a local branch (demo / development only)
  prr index                         fetch latest develop and refresh the graph
  prr impact <name>                 what depends on a symbol, file, table or endpoint
  prr audit                         references on develop that point at nothing (gaps that reached develop)
  prr ui | prr stats | prr doctor
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import typer

from .config import REPO_ROLES, SEVERITIES, severity_rank
from .config import get_settings as _load_settings

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Knowledge-graph PR reviewer (Angular + .NET + SQL Server)")


def get_settings():
    """Settings, or a clear message and exit 1 when a setting is invalid (e.g. PRR_FAIL_ON=severe)."""
    from pydantic import ValidationError

    try:
        return _load_settings()
    except ValidationError as exc:
        for err in exc.errors():
            typer.secho(f"Invalid configuration: {err.get('msg', err)}".replace("Value error, ", ""), fg="red", err=True)
        raise typer.Exit(1)


def _parse(s, url: str):
    from .platforms import parse_pr_url

    return parse_pr_url(url, s.github_api_url, s.host_list("github"), s.host_list("azure"))


def llm_ok(result) -> bool:
    """Whether the AI review ran and returned a report (threads of AI findings are only closed when it did)."""
    llm = getattr(result, "llm", None) or {}
    return bool(llm.get("called")) and not llm.get("error")


def _log(msg: str) -> None:
    typer.secho(f"- {msg}", fg=typer.colors.BRIGHT_BLACK, err=True)


def _emit(doc: dict, fmt: str, out: Optional[Path]) -> None:
    from .report import render_html, render_markdown

    if fmt == "json":
        text = json.dumps(doc, indent=2)
    elif fmt == "html":
        text = render_html(doc)
    else:
        text = render_markdown(doc)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        _log(f"wrote {out}")
    else:
        typer.echo(text)


def _sync(s, offline: bool, require: Optional[str] = None) -> None:
    """Fetch the latest base branch of all repos and refresh the graph, before every review."""
    from .builder import SyncError, sync_baseline

    try:
        report = sync_baseline(s, offline=offline or None, log=_log, require=require)
    except SyncError as exc:
        typer.secho(str(exc), fg="red", err=True)
        raise typer.Exit(1)
    for err in report.errors:
        typer.secho(f"! {err}", fg=typer.colors.YELLOW, err=True)


def _status(doc: dict, fail_on: str) -> tuple[bool, str]:
    """(failed?, description) for the --gate exit code."""
    from .report import pr_status

    state, desc = pr_status(doc, fail_on)
    return state == "failed", desc


def _inline_items(doc: dict, min_severity: str) -> list[dict]:
    return [i for i in doc["issues"] + doc["regressions"]
            if i["location"]["file"] and i["location"]["line"]
            and severity_rank(i["severity"]) <= severity_rank(min_severity)]


@app.command()
def index(
    role: Optional[list[str]] = typer.Option(None, "--repo", help="Only these repos (webapp/webapi/database)"),
    no_devdb: bool = typer.Option(False, "--no-devdb", help="Skip dev DB structure introspection"),
    offline: bool = typer.Option(False, "--offline", help="Don't fetch; index the local refs as they are"),
    branch: Optional[str] = typer.Option(None, "--branch", help="Baseline branch (default PRR_BASE_BRANCH), e.g. release/v1.34"),
):
    """Fetch the latest base branch and incrementally refresh the baseline knowledge graph."""
    from .builder import index_baseline

    s = get_settings()
    s = s.for_branch(branch) if branch else s
    roles = role or s.configured_roles()
    if not roles:
        typer.secho("No repos configured. Set PRR_WEBAPP_PATH / PRR_WEBAPI_PATH / PRR_DATABASE_PATH.", fg="red", err=True)
        raise typer.Exit(1)
    if role or no_devdb:
        report = index_baseline(s, roles, with_devdb=not no_devdb, log=_log)
        for err in report.errors:
            typer.secho(f"! {err}", fg=typer.colors.YELLOW, err=True)
    else:
        _sync(s, offline)
    _stats_line(s)


@app.command()
def review(
    pr_url: str = typer.Argument(..., help="GitHub or Azure DevOps pull request URL"),
    repo: Optional[str] = typer.Option(None, "--repo", help="Repo role of the PR if auto-detection fails"),
    post: bool = typer.Option(False, "--post", help="Post summary + inline comments + status to the PR"),
    fmt: str = typer.Option("md", "--format", help="md | json | html"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write the report to a file"),
    gate: bool = typer.Option(False, "--gate", help="Exit 2 when findings/risk reach PRR_FAIL_ON"),
    offline: bool = typer.Option(False, "--offline", help="Skip fetching develop (review may use stale code)"),
    related: Optional[list[str]] = typer.Option(None, "--related", help="URL of a related PR of the same feature (repeatable)"),
    no_related: bool = typer.Option(False, "--no-related", help="Do not look for related PRs automatically"),
    no_rerun_related: bool = typer.Option(False, "--no-rerun-related",
                                          help="With --post, do not re-review the related open PRs afterwards"),
):
    """Fetch latest develop, refresh the graph, then review the PR (dev mode prints, CI mode --post)."""
    s = get_settings()
    ctx: dict = {}
    try:
        _review_pr(s, pr_url, repo, post, fmt, out, gate, offline, related or [], not no_related, ctx,
                   rerun_related=post and s.rerun_related and not no_rerun_related)
    except typer.Exit:
        raise
    except Exception as exc:  # a tool problem must not block the PR unless strict mode is on
        typer.secho(f"PR Reviewer could not complete this review: {exc}", fg="red", err=True)
        _report_failure(s, pr_url, _short_error(exc), post, ctx)
        if s.strict:
            raise typer.Exit(1)
        typer.secho("The pull request is not blocked (set PRR_STRICT=true to fail the build on tool errors).",
                    fg=typer.colors.YELLOW, err=True)


class BaselineFetchError(RuntimeError):
    """The latest base branch could not be fetched, so the review was stopped."""


def _short_error(exc: BaseException) -> str:
    from .analysis.secrets import redact

    text = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
    return redact(text)[:300]


def _report_failure(s, pr_url: str, message: str, post: bool, ctx: dict) -> None:
    """Make a review that could not run visible instead of a silent green check: a pipeline warning (build shows
    'succeeded with issues'), and with --post an `error` status plus a comment on the pull request."""
    import os

    text = f"PR Reviewer could not complete the review: {message}"
    level = "error" if s.strict else "warning"
    if os.environ.get("TF_BUILD"):          # Azure Pipelines logging commands (read from stdout)
        print(f"##vso[task.logissue type={level}]{text}", flush=True)
        print(f"##vso[task.complete result={'Failed' if s.strict else 'SucceededWithIssues'};]", flush=True)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level} title=PR Reviewer::{text}", flush=True)
    if not post:
        return
    try:
        platform = ctx.get("platform")
        if platform is None:
            from .platforms import get_platform

            platform = get_platform(_parse(s, pr_url), s)
        if s.strict:   # the comment must match the build result: strict = the check failed and blocks
            platform.post_error(message, blocking=True)
        else:
            platform.post_error(message)
        _log("posted 'review not completed' status and comment")
    except Exception as exc2:  # e.g. no token at all: nothing can be posted, the pipeline warning above remains
        typer.secho(f"Could not report the failure on the pull request either: {_short_error(exc2)}",
                    fg=typer.colors.YELLOW, err=True)


def _review_pr(s, pr_url, repo, post, fmt, out, gate, offline, related_urls, auto_related, ctx=None,
               rerun_related: bool = False, trigger: Optional[str] = None) -> None:
    """Review one PR. `trigger` = this is an automatic re-review caused by an update of that related PR: the baseline is
    already fresh, nothing is printed, and only the comment and status are refreshed (never a vote or a build result)."""
    from .analysis.engine import review as run_review
    from .platforms import detect_role, get_platform, out_of_scope, web_link_factory
    from .related import resolve_related

    pr = _parse(s, pr_url)
    role = repo or detect_role(s, pr.repo_name)
    if role not in REPO_ROLES:
        typer.secho(f"Can't tell whether '{pr.repo_name}' is the webapp, webapi or database repo. "
                    f"Pass --repo or set PRR_REPO_MAP.", fg="red", err=True)
        raise typer.Exit(1)
    platform = get_platform(pr, s)
    if ctx is not None:
        ctx["platform"] = platform
    reason = out_of_scope(s, platform.target_branch())  # cheap check first: nothing is fetched for a PR we skip
    if reason:
        typer.secho(reason, fg=typer.colors.YELLOW)
        if post:
            latest = getattr(platform, "latest_iteration", None)   # Azure DevOps: attach the status to the push
            iteration = latest() if callable(latest) else None
            if iteration:
                platform.set_status("notApplicable", reason, iteration_id=iteration)
            else:
                platform.set_status("notApplicable", reason)
        return
    if s.ai_missing():   # mandatory: checked before anything is fetched; reported on the PR like any tool error
        from .analysis.engine import AiNotConfigured

        raise AiNotConfigured(s.ai_missing())
    s = s.for_branch(platform.target_branch())  # the baseline is the branch the PR targets (develop, release/v1.34, …)
    try:
        if trigger is None:   # a re-review runs right after the triggering review synced this same branch
            _sync(s, offline, require=role)
    except typer.Exit:
        # develop could not be fetched: the review stops (it never compares with stale code). This is a tool error like
        # any other: `review` reports it (pipeline warning, `error` status and comment) and exits 0, or 1 with PRR_STRICT.
        raise BaselineFetchError(f"the latest {s.base_branch} could not be fetched (see the pipeline log)") from None
    _log(f"fetching {pr.platform} PR #{pr.number} ({pr.repo_name}, {role})")
    cs = platform.fetch_changeset(role)
    big = s.too_large(cs)
    if big:   # never crash the agent on a mis-targeted PR: say so on the PR instead
        typer.secho(big, fg=typer.colors.YELLOW, err=True)
        if post and cs.meta.get("iteration"):            # Azure DevOps: attach the status to the push
            platform.set_status("notApplicable", big, iteration_id=cs.meta["iteration"])
        elif post:
            platform.set_status("notApplicable", big)
        return
    related, related_notes = resolve_related(s, platform, cs, role, related_urls, auto_related, _log)
    result = run_review(s, cs, log=_log, related=related)
    result.notes = related_notes + result.notes
    if trigger:
        result.notes.insert(0, f"Re-reviewed automatically because related pull request {trigger} was updated. This "
                               f"refreshed this comment and the pr-reviewer/risk status only: approvals are unchanged, "
                               f"and this pull request's own build result is not re-run (re-queue it if it failed).")
    if offline or s.offline:
        result.notes.insert(0, f"Run offline: {s.base_branch} was not fetched, so the baseline may be stale.")
    from .report import build_document, fingerprints, pr_status, render_markdown

    doc = build_document(result, web_link_factory(s, pr, role, cs.head_sha))
    if trigger is None:
        _emit(doc, fmt, out)
    state, desc = pr_status(doc, s.fail_on)
    if post:
        posted = platform.post(cs, render_markdown(doc), _inline_items(doc, s.inline_min_severity), (state, desc),
                               current=fingerprints(doc), llm_ok=llm_ok(result))
        _log(f"posted: summary {posted['summary']}, {posted['inline']} inline, {posted['skipped_inline']} skipped, "
             f"{posted.get('resolved', 0)} resolved, {posted.get('reopened', 0)} reopened")
        if rerun_related and trigger is None:
            _rerun_related(s, related, f"#{pr.number} ({pr.repo_name})", offline)
    if gate and state == "failed":
        raise typer.Exit(2)


def _rerun_related(s, related, trigger: str, offline: bool) -> None:
    """Re-review each related open PR with this PR's latest changes, one level deep (a re-review never triggers more
    re-reviews). Each one is independent and best effort: a failure is logged and never changes this PR's result."""
    if not related:
        return
    _log(f"re-reviewing {len(related)} related pull request(s) with the changes of {trigger}")
    for r in related:
        try:
            _review_pr(s, r.url, r.role, True, "md", None, False, offline, [], True, None, trigger=trigger)
            _log(f"re-reviewed related #{r.number} ({r.repo_name})")
        except typer.Exit:
            typer.secho(f"! related #{r.number} ({r.repo_name}) was not re-reviewed", fg=typer.colors.YELLOW, err=True)
        except Exception as exc:  # e.g. the pipeline token may not post to that repo's PRs
            typer.secho(f"! related #{r.number} ({r.repo_name}) could not be re-reviewed: {_short_error(exc)}",
                        fg=typer.colors.YELLOW, err=True)


@app.command("review-local")
def review_local(
    repo: str = typer.Option(..., "--repo", help="webapp | webapi | database"),
    head: str = typer.Option("HEAD", "--head", help="Ref to review, or WORKTREE for uncommitted changes"),
    base: Optional[str] = typer.Option(None, "--base", help="Base ref (default: origin/<base branch>)"),
    fmt: str = typer.Option("md", "--format", help="md | json | html"),
    out: Optional[Path] = typer.Option(None, "--out"),
    gate: bool = typer.Option(False, "--gate"),
    offline: bool = typer.Option(False, "--offline", help="Skip fetching develop (review may use stale code)"),
    target: Optional[str] = typer.Option(None, "--target", help="Branch the change would merge into (default "
                                                                 "PRR_BASE_BRANCH), e.g. release/v1.34"),
    with_: Optional[list[str]] = typer.Option(None, "--with", help="A related branch of another repo reviewed together "
                                                                    "with this one, role=branch (repeatable), e.g. "
                                                                    "--with database=Feature/PBI-123/db"),
):
    """Fetch the latest target branch, refresh the graph, then review a local branch (or working tree)."""
    from .analysis.changeset import changeset_from_git
    from .analysis.engine import review as run_review
    from .builder import repo_for
    from .platforms import web_link_factory

    from .gitio import GitError, check_ref

    s = get_settings()
    if s.ai_missing():
        typer.secho(s.ai_missing(), fg="red", err=True)
        raise typer.Exit(1)
    if repo not in REPO_ROLES:
        raise typer.BadParameter(f"--repo must be one of {', '.join(REPO_ROLES)}")
    pairs: list[tuple[str, str]] = []
    for spec in with_ or []:
        r, _, br = spec.partition("=")
        r, br = r.strip(), br.strip()
        if r not in REPO_ROLES or r == repo or not br:
            raise typer.BadParameter(f"--with expects role=branch with a role other than {repo} (got {spec!r})")
        pairs.append((r, br))
    try:   # a value starting with '-' would be read by git as an option
        check_ref(head)
        if base is not None:
            check_ref(base)
        for _, br in pairs:
            check_ref(br)
    except GitError as exc:
        raise typer.BadParameter(str(exc))
    git = repo_for(s, repo)
    if git is None or not git.is_repo():
        typer.secho(f"PRR_{repo.upper()}_PATH is not a git repo", fg="red", err=True)
        raise typer.Exit(1)
    s = s.for_branch(target) if target else s
    _sync(s, offline, require=repo)
    base_ref = base or git.resolve_base_ref(s.base_ref if s.base_ref != "WORKTREE" else "", s.base_branch)
    cs = changeset_from_git(git, repo, base_ref, head, max_files=s.max_changed_files)
    if not cs.files:
        typer.echo(f"No changes between {head} and {base_ref}.")
        return
    big = s.too_large(cs)
    if big:
        typer.secho(big, fg=typer.colors.YELLOW, err=True)
        return
    related = []
    for r, br in pairs:
        from .related import RelatedPR

        g2 = repo_for(s, r)
        if g2 is None or not g2.is_repo():
            typer.secho(f"--with {r}=…: PRR_{r.upper()}_PATH is not a git repo", fg="red", err=True)
            raise typer.Exit(1)
        try:
            base2 = g2.resolve_base_ref(s.base_ref if s.base_ref != "WORKTREE" else "", s.base_branch)
            rcs = changeset_from_git(g2, r, base2, br)
        except GitError as exc:
            typer.secho(f"--with {r}={br}: {exc}", fg="red", err=True)
            raise typer.Exit(1)
        related.append(RelatedPR(r, 0, r, br, "", "added by hand (local branch)", rcs, source_branch=br))
        _log(f"related: {r} branch {br}, {len(rcs.files)} file(s)")
    result = run_review(s, cs, log=_log, related=related)
    if offline or s.offline:
        result.notes.insert(0, f"Run offline: {s.base_branch} was not fetched, so the baseline may be stale.")
    from .report import build_document

    doc = build_document(result, web_link_factory(s, None, repo, cs.head_sha))
    _emit(doc, fmt, out)
    if gate and _status(doc, s.fail_on)[0]:
        raise typer.Exit(2)


@app.command()
def impact(
    query: str = typer.Argument(..., help="Symbol, file path, table, column or endpoint (substring match)"),
    depth: int = typer.Option(4, "--depth"),
):
    """Show what depends on a node in the baseline graph."""
    from .analysis.diff import NodeChange
    from .analysis.impact import compute_impact
    from .builder import build_graph, load_facts

    s = get_settings()
    g = build_graph(load_facts(s), sql_layout=s.sql_layout).graph
    matches = g.find(query)
    if not matches:
        typer.echo("No matching node.")
        raise typer.Exit(1)
    if len(matches) > 1:
        typer.echo(f"{len(matches)} matches (showing impact of all):")
        for n in matches:
            typer.echo(f"  {n.kind:14} {n.id}")
    changes = {n.id: NodeChange(n.id, "modified", n, n, ["query"]) for n in matches}
    result = compute_impact(g, g, changes, max_depth=depth)
    by_repo = result.by_repo()
    typer.echo(f"\n{len(result.items)} dependent node(s):")
    for repo_name in sorted(by_repo):
        typer.secho(f"\n[{repo_name}]", bold=True)
        for i in sorted(by_repo[repo_name], key=lambda i: (i.depth, i.node.file)):
            typer.echo(f"  d{i.depth} {i.confidence:.2f}  {i.node.kind:14} {i.node.name:40} {i.node.file}:{i.node.line}")


@app.command()
def audit(
    include_all: bool = typer.Option(False, "--all", help="Also same-layer gaps (template / model reads, C# members, "
                                                          "procedures referencing missing tables)"),
    kind: Optional[list[str]] = typer.Option(None, "--kind", help="Only these reference kinds (http, api_field, ef_column, ...)"),
    fmt: str = typer.Option("text", "--format", help="text | markdown | json"),
    out: Optional[Path] = typer.Option(None, "--out", help="Write to a file instead of stdout"),
    offline: bool = typer.Option(False, "--offline", help="Don't fetch; audit the local refs as they are"),
    fail_if_found: bool = typer.Option(False, "--fail-if-found", help="Exit 1 when anything is found (scheduled pipelines)"),
    branch: Optional[str] = typer.Option(None, "--branch", help="Branch to audit (default PRR_BASE_BRANCH), e.g. release/latest"),
):
    """List references on the baseline (develop) that point at nothing, across the three code bases."""
    from .analysis.audit import audit as run_audit, render_markdown as audit_md, render_text as audit_text
    from .builder import build_graph
    from .graph.store import FactStore

    s = get_settings()
    s = s.for_branch(branch) if branch else s
    _sync(s, offline)
    store = FactStore(s.graph_path)
    try:
        fact_list, meta = store.snapshot([f"base:{r}" for r in REPO_ROLES] + ["missing"])
    finally:
        store.close()
    if not fact_list:
        typer.secho(f"No baseline graph at {s.graph_path}. Run `prr index` first.", fg="red", err=True)
        raise typer.Exit(1)
    g = build_graph({(f.repo, f.path): f for f in fact_list}, sql_layout=s.sql_layout).graph
    items = run_audit(g, include_same_layer=include_all)
    for r, why in (meta.get("missing") or {}).items():
        _log(f"not audited: {why}")
    if kind:
        items = [i for i in items if i.kind in set(kind)]
    baseline = {r: meta.get(f"base:{r}") or {} for r in REPO_ROLES}
    if fmt == "json":
        text = json.dumps({"baseline": baseline, "count": len(items), "items": [i.to_dict() for i in items]}, indent=2)
    elif fmt == "markdown":
        text = audit_md(items, baseline)
    else:
        text = audit_text(items, baseline)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        _log(f"wrote {out} ({len(items)} item(s))")
    else:
        typer.echo(text)
    if fail_if_found and items:
        raise typer.Exit(1)


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1", "--host", help="0.0.0.0 inside Docker"),
    port: int = typer.Option(8080, "--port"),
):
    """Web UI: run reviews and follow every step, from fetching develop to the final report."""
    from .ui import serve

    serve(host, port)


@app.command()
def stats():
    """Summarise the baseline graph."""
    _stats_line(get_settings(), verbose=True)


def _stats_line(s, verbose: bool = False) -> None:
    from .builder import build_graph, load_facts

    facts = load_facts(s)
    if not facts:
        typer.echo("Graph is empty.")
        return
    g = build_graph(facts, sql_layout=s.sql_layout).graph
    st = g.stats()
    typer.echo(f"graph: {sum(st['nodes'].values())} nodes, {sum(st['edges'].values())} edges")
    if verbose:
        typer.echo(json.dumps(st, indent=2))
        unlinked = [n for n in g.by_kind("http_call") if not g.out_edges(n.id, "fetches")]
        if unlinked:
            typer.echo(f"\n{len(unlinked)} Angular HTTP call(s) not matched to an API endpoint:")
            for n in unlinked[:30]:
                typer.echo(f"  {n.name:50} {n.file}:{n.line}  ({n.attrs.get('raw_url', '')})")


@app.command()
def doctor():
    """Check configuration, repos, base refs, dev DB and tokens."""
    from .builder import base_ref_for, repo_for

    s = get_settings()
    ok = True

    def check(cond: bool, msg: str, hint: str = "") -> None:
        nonlocal ok
        ok &= cond
        typer.secho(f"{'[ok]  ' if cond else '[fail]'} {msg}" + (f"  ({hint})" if hint and not cond else ""),
                    fg=typer.colors.GREEN if cond else typer.colors.RED)

    for role in REPO_ROLES:
        r = repo_for(s, role)
        if r is None:
            typer.secho(f"[--]   {role}: not configured (PRR_{role.upper()}_PATH)", fg=typer.colors.YELLOW)
            continue
        check(r.path.exists(), f"{role}: {r.path} exists")
        if r.path.exists():
            try:
                check(True, f"{role}: baseline ref {base_ref_for(s, r)}")
            except Exception as exc:
                check(False, f"{role}: baseline ref", str(exc))
    check(s.graph_path.parent.exists() or True, f"graph cache: {s.graph_path}")
    if s.dev_db_connection:
        try:
            from .indexers.db_schema import introspect

            ops = introspect(s.dev_db_connection, timeout=10)
            check(True, f"dev DB reachable ({sum(1 for o in ops if o['op'] == 'create_table')} tables)")
        except Exception as exc:
            check(False, "dev DB reachable", str(exc))
    else:
        typer.secho("[--]   dev DB: not configured (optional, PRR_DEV_DB_CONNECTION)", fg=typer.colors.YELLOW)
    typer.secho(f"{'[ok]  ' if s.openai_api_key and s.openai_model else '[--]  '} OpenAI: "
                f"{'configured (' + s.openai_model + ')' if s.openai_api_key and s.openai_model else 'not configured, AI review will be skipped'}")
    typer.secho(f"{'[ok]  ' if (s.azure_devops_token or s.system_access_token) else '[--]  '} Azure DevOps token")
    typer.secho(f"{'[ok]  ' if s.github_token else '[--]  '} GitHub token")
    # PRR_FAIL_ON / PRR_INLINE_MIN_SEVERITY are validated when the settings load (an invalid value stops here).
    check(s.inline_min_severity in SEVERITIES, f"PRR_INLINE_MIN_SEVERITY={s.inline_min_severity}", f"one of {SEVERITIES}")
    check(True, f"PRR_FAIL_ON={s.fail_on}")
    if not ok:
        raise typer.Exit(1)


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
