# PR Reviewer

Automated pull-request review for the OneView platform: the Angular web app, the .NET Web API and the
SQL Server database. It reviews the changes in a feature branch against the latest version of the branch the pull
request targets (`develop`, `release/latest`, `release/v1.34`, …) in all three code
bases, using a knowledge graph of the whole system, and posts a structured review on the pull request.

## What it does

For every pull request it answers three questions:

1. **Does this change break anything, anywhere?** A change in one repository is checked against every place
   that depends on it in all three, including code the pull request does not touch. Examples: an API property
   renamed while Angular screens still read it, a column renamed while stored procedures and EF Core mappings
   still use it, an endpoint moved while the UI still calls the old route.
2. **Does it introduce security issues or blockers?** Committed credentials, injection, weakened authorization,
   data loss, migrations that fail on production data.
3. **What could regress?** Behaviour changes for existing callers, traced through the knowledge graph.

The result is a review comment written for developers: each issue has a location, the problem, its impact, the
affected areas and the expected resolution, in plain language with exact names. A comment can be handed to a
developer or an AI coding assistant as-is.

## How a review works

```
 1  Fetch the target branch     git fetch of the PR's target branch (develop, release/…) in all three repositories
 2  Update knowledge graph      re-parse only the files that changed on that branch (one graph cache per branch)
 3  Load pull-request changes   changed files from Azure DevOps (or GitHub)
 4  Build baseline graph        target branch: Angular app, Web API and database, linked together
 5  Apply the changes           target branch + this feature branch
 6  Semantic diff               which definitions, contracts and schema objects changed
 7  Blast radius                everything that depends on the changed definitions
 8  Breaking-change checks      deterministic rules over the two graphs, plus secret detection
 9  AI review report            OpenAI, given only the changes and their graph context
10  Risk score                  findings, blast radius, change size, defect history, test coverage
```

Checks beyond breaking references (all deterministic, from the two graphs):
- **Missing permission:** a new Web API endpoint without the permission attribute that nearly every other endpoint has
  (`[HasPermission]` on 88% of OneView's endpoints), on the action or its controller. Learned from the baseline, so it
  needs no configuration; `[AllowAnonymous]` is respected.
- **New files missing from the database project:** a new table, view or procedure that the explicit `.sqlproj`
  (`<Build Include>`) doesn't list is never deployed.
- **Optional vs required parameters:** a new query parameter callers can omit (default, nullable, value type) is "to
  verify", not "callers break"; `[Required]` / `[BindRequired]` ones still break.
- **Release scripts:** a script that drops a column or table still used by an EF entity or procedure is high, and names them.
- **Re-pointed EF entity:** an entity mapped to a real table on the baseline that now points at a table that doesn't
  exist is high (it fails with "invalid object name"), not the low "maybe keyless" case.

Guarantees:

- **Always the latest target branch.** Step 1 runs on every review. A PR into `release/v1.34` is compared with
  `release/v1.34` of every repository that has that branch; a repository without it is left out of the cross-layer
  checks, and the comment says so. If a repository cannot be fetched the review
  stops instead of comparing with stale code.
- **Only the feature branch.** Issues are reported only for what the branch's own changes introduce. Unchanged
  code appears only as an affected area. Pull requests are raised after merging the latest develop.
- **Independent of the pull-request text.** The title and description are never used; the review is based on
  the code only.
- **Minimal AI context.** The model receives the changed code, the graph context for it and short excerpts of
  the affected code (typically around 10k tokens), never the whole codebase. Secret values are masked.

## The pull-request comment

```
Code Review: Changes required
2 issue(s) must be resolved before merging (1 critical, 1 high).

  Risk                        High (70/100)
  Scope                       1 file, 2 lines changed in the Web API (feature/x into develop)
  Issues to resolve           2 (1 critical, 1 high)
  Regression risks to verify  0
  Reviewed against            latest develop: Angular app f3c51f7c, Web API 7c99aff3, Database af1c34d4

Summary
Issues to resolve
  1. <title>
     Severity | Category | Source          Location: layer, file, line
     Problem.   Impact.   Affected areas (layer, symbol, file:line).   Expected resolution.
Regression risks to verify
Change impact (files affected per layer)
Risk score breakdown
```

The summary comment is updated in place on every run. Inline comments are added on the changed lines for issues
at or above `PRR_INLINE_MIN_SEVERITY`, and the pull-request status is set from `PRR_FAIL_ON`. On Azure DevOps, inline
threads of issues that are no longer reported are resolved as fixed, and reopened if the issue comes back. If the review
cannot run (token, network, API), the pull request gets an `error` status and a "not completed" comment instead of a
silent green check. Known issues and their fixes: [docs/known-issues.md](docs/known-issues.md).

## One feature, several pull requests

A feature usually spans the Angular app, the Web API and the database, each with its own PR and branch name.
Reviewing one of them against plain `develop` would report "stored procedure not found" for something that lives
in the sibling PR. So a review also looks for the related PRs of the same feature:

1. **Linked work items** (Azure DevOps): this PR's tasks, their parent PBI, every sibling task, and the PRs linked
   to those. Needs the `Work Items: Read` scope on the token.
2. **PBI / story number** in branch names and titles of the other repos' open PRs (fallback).
3. **By hand**: `prr review <url> --related <other PR url>` or the "Related pull requests" box in the web UI.

Only active PRs to the same target branch are used. Their changes are applied to the baseline (develop + related),
then this PR is applied on top, so only this PR is judged. What this PR uses from a related PR is listed as
**Merge order**. A reference into another layer that exists nowhere yet is shown as **Waiting on companion
changes** (verdict "Awaiting companion changes", PR status `pending`), not as a defect, until that layer's PR is
raised; re-run the review then. Keep the PR status check **required**: `pending` is what stops an Angular PR from
merging before the Web API change it needs.

The check also runs the other way. When the Web API PR is reviewed with the Angular PR as a related PR, anything the
Angular PR calls in the Web API that this PR still doesn't provide is listed under "To verify" as **Related Angular
app PR #N needs `X`, which this PR does not provide** (likewise database PR ← Web API PR). It never fails the Web API
PR, because the mistake may be in either PR; the Angular PR's own review reports it as a defect once it is re-run.
Merge in dependency order: database, then Web API, then Angular app.

**Locally**, review a branch together with the other layers' branches of the same feature with `--with`:
`prr review-local --repo webapi --head Feature/PBI-123/api --with database=Feature/PBI-123/db --with webapp=Feature/PBI-123/ui`. Test branches for every scenario: [docs/test-branches.md](docs/test-branches.md).

**Related PRs are re-reviewed automatically.** After a review is posted (`--post`), every related open PR it found
is reviewed again with this PR's latest changes, so a waiting Angular PR stops saying "Awaiting companion changes" as
soon as the Web API PR it needs is pushed, without anyone re-queuing it. This goes one level only (a re-review never
triggers further re-reviews) and changes only that PR's summary comment, its inline threads and its
`pr-reviewer/risk` status; the comment says it was re-reviewed and why. Approvals and votes are never touched, and
that PR's own build is not re-run: if you gate on the build result (`--gate`) and it failed, re-queue it, or gate on
the `pr-reviewer/risk` status with a status policy instead, which the re-review does update. A re-review that fails
(for example the pipeline identity cannot post to that repository) is logged and never affects this PR's result.
Switch it off with `PRR_RERUN_RELATED=false` or `--no-rerun-related`.

### Baseline audit

A review only reports what its PR introduces, so a gap that reached `develop` (for example, an Angular PR merged
while it was still waiting on its Web API change) is never mentioned again. `prr audit` lists every cross-layer
reference on the latest `develop` that points at nothing, with a likely cause for each:

- Angular calls to API endpoints that don't exist (no such controller, the controller has no such action, a URL with
  stray whitespace, or a URL built at runtime that can't be checked)
- Angular model fields the API doesn't return, EF Core properties and entities without a column or table, stored
  procedures, tables and columns the Web API uses that the database project doesn't define

`--all` adds same-layer gaps (template reads, C# members, procedures referencing missing tables) and calls to static
files. `--format markdown|json`, `--out <file>`, `--kind http` and `--fail-if-found` (exit 1) make it suitable for a
scheduled pipeline.

If the PR branch is behind its target, the review uses the merge result (develop + PR), so other people's later
changes to the same files are not reported as removed by this PR.

AI findings are advice: they are shown as "AI-suggested" under "To verify", never block, and never fail the gate.

## Running it

Everything runs in Docker.

```bash
cp .env.example .env          # repository paths, Azure DevOps token, OpenAI key and model
docker compose build
docker compose up -d ui       # web UI on http://localhost:8080
```

In the UI, paste a pull-request URL and run the review. Each step is shown as it runs. The result has two views:
**Review** (the document above, with *Post to pull request* and *Copy as PR comment*) and **Impact graph** (how the
change reaches the other layers). *Explore graph* answers "what depends on this?" for any table, column, DTO,
endpoint, service or component.

Command-line equivalents:

```bash
docker compose run --rm prr review <pull-request-url>                     # print the review
docker compose run --rm prr review <pull-request-url> --post              # post it to the pull request
docker compose run --rm prr review-local --repo webapi --head feature/x   # local branch, demo only
docker compose run --rm prr impact app.cpplan                             # what depends on a table
docker compose run --rm prr audit                                         # gaps on develop between the layers
docker compose run --rm prr audit --branch release/latest                 # … or on a release branch
docker compose run --rm prr review-local --repo webapi --head fix/x --target release/v1.34
docker compose run --rm prr audit --format markdown --out reports/audit.md
docker compose run --rm prr doctor                                        # configuration check
docker compose run --rm test                                              # test suite
```

`review-local` reads branches from the local checkouts. On macOS, Docker may not see some remote branches of a
repository whose branch names differ only in case (`Feature/…` and `feature/…`); reviews of real pull requests are
not affected (their changes come from Azure DevOps or GitHub).

Fetching inside Docker uses the macOS SSH agent (run `ssh-add --apple-use-keychain ~/.ssh/id_rsa` once) or the
Azure DevOps token over HTTPS.

## CI integration (Azure DevOps)

To run it on your own server with no manual steps, follow [docs/hosting-on-prem.md](docs/hosting-on-prem.md).

1. Add [pipelines/azure/azure-pipelines.example.yml](pipelines/azure/azure-pipelines.example.yml) to each of the
   three repositories (adjust the repository names) and create a pipeline from it.
2. Create a variable group `pr-reviewer` with `OPENAI_API_KEY` (secret) and `PRR_OPENAI_MODEL`.
3. Grant the project build service *Contribute to pull requests* on the repositories.
4. Add the pipeline as a **Build Validation** policy on `develop` and on the release branches (a cross-repo policy on
   `release/*` covers new version branches). Set its build expiration to *immediately when the branch is updated*.

Merges to `develop` and `release/*` keep each branch's graph cache warm; pull-request builds review and comment. A GitHub Action is
provided in [.github/actions/pr-review](.github/actions/pr-review/action.yml).

## Configuration

All settings are environment variables (see [.env.example](.env.example)).

| Variable | Purpose |
|---|---|
| `PRR_WEBAPP_PATH`, `PRR_WEBAPI_PATH`, `PRR_DATABASE_PATH` | Repository checkouts |
| `PRR_BASE_BRANCH` | Default baseline for `prr index`, `prr audit` and local reviews, `develop`. A pull request always uses its own target branch |
| `PRR_TARGET_BRANCHES` | Target branches whose pull requests are reviewed, glob patterns (default `develop,release/*,hotfix/*`; `*` = all). Other PRs get a `notApplicable` status |
| `PRR_REPO_MAP` | Remote repository name to role, if it cannot be detected |
| `AZURE_DEVOPS_TOKEN` | PAT with Code (Read), Pull Request Threads (Read and Write) and Work Items (Read; finds related PRs) |
| `OPENAI_API_KEY`, `PRR_OPENAI_MODEL` | **Required.** Every review includes the AI review and there is no switch to turn it off. Without these, a review doesn't run: the CLI and web UI refuse with a clear message, and a pipeline run reports a "review not completed" error on the PR (not blocking unless `PRR_STRICT`). If the OpenAI call itself fails during a review, the graph findings are still posted and the summary says the AI review failed |
| `PRR_DEV_DB_CONNECTION` | Optional dev SQL Server, read for structure only |
| `PRR_INLINE_MIN_SEVERITY`, `PRR_FAIL_ON` | Inline comment threshold, pull-request status threshold |
| `PRR_RELATED_AUTO`, `PRR_RELATED_MAX` | Look for related PRs automatically (default on), and how many to apply (default 8) |
| `PRR_REVIEW_RULES` | Folder of team rules the AI review applies: `common.md` plus `webapp.md` / `webapi.md` / `database.md` (default: `review-rules/` in this project). A repo can add its own `.prr/review-rules.md`; rules are always read from the target branch, never from the PR, so a PR can't change the rules it is checked against |
| `PRR_RERUN_RELATED` | After posting, re-review the related open PRs too (default on; one level, comment and status only) |
| `PRR_MAX_CHANGED_FILES`, `PRR_MAX_CHANGED_LINES` | A change above these sizes (default 1,500 files / 300,000 lines) is not reviewed: it gets a `notApplicable` status saying it is too large and to check its target branch. This is usually a develop-based branch opened against `release/*`, and reviewing it could run the agent out of memory |
| `PRR_STRICT` | Fail the build on tool errors. Default off: a tool error (token, network, API, or a repository whose latest develop cannot be fetched, in which case the review stops rather than compare with stale code) exits 0, marks the build *succeeded with issues*, and posts an `error` status and a comment saying the pull request is not blocked. On: the same errors exit 1, the task result is *Failed*, and the comment says the check failed and blocks the pull request until the review is re-run |
| `PRR_SQL_LAYOUT` | Detected automatically (`auto`). Override with `ssdt` (object-definition folders are the truth), `migrations` (versioned scripts in version order) or `path` |
| `PRR_UI_ALLOWED_HOSTS` | Extra host names the web UI accepts besides localhost (it refuses other hosts, cross-site requests and non-JSON POSTs) |
| `PRR_GITHUB_HOSTS`, `PRR_AZURE_HOSTS` | Extra GitHub Enterprise / Azure DevOps Server hosts a pull-request URL may point to. Tokens are only sent to github.com, dev.azure.com, `*.visualstudio.com` and these hosts, decided from the parsed host name only (URLs with user info, backslashes or non-ASCII host names are refused) |

In Azure Pipelines, secret variables are not exported to a step on their own: the template maps every variable it
passes to the container (`OPENAI_API_KEY`, `PRR_GIT_FETCH_TOKEN`, `PRR_DEV_DB_CONNECTION`, `PRR_STRICT`, …) in the
step's `env:` block. Variables that are not defined (they arrive as the literal `$(NAME)`) or are empty are ignored and
the default applies.

## Architecture

```
src/pr_reviewer/
  config.py        settings from environment variables
  gitio.py         git access: fetch the target branch, read files at a ref, history
  graph/           knowledge-graph model and the incremental SQLite cache
  indexers/        Angular (TypeScript and templates), C# (ASP.NET Core, EF Core), T-SQL, dev database
  linkers/         cross-layer links: UI calls to API endpoints, TS models to C# DTOs, EF Core to tables, SQL
  builder.py       fetch and index the baseline, build graphs, apply a change set
  analysis/        change set, semantic diff, blast radius, rules, secret detection, AI review, risk, engine
  report/          the review document and its Markdown and HTML renderings
  platforms/       Azure DevOps and GitHub: read pull requests, post comments and status
  ui/              web UI
  cli.py           prr command
```

Scale on the OneView repositories: about 6,300 files indexed in roughly 20 seconds on the first run (incremental
afterwards), a graph of about 76,000 nodes, and 30 to 60 seconds per review including the AI step.

## Secret detection

Credentials a pull request adds are a critical issue. A credential that was already on the target branch before the
pull request (for example, a reformatted `appsettings.json`) is reported once per file as **existing-secret** (medium,
never blocks), with the advice to move it to Key Vault and rotate it. Deliberate test values can be allowed in a
`.prr-secrets-allow` file at the repository root: one glob path pattern per line, or `re:<regex>` matched against the
value or the line. The allowlist is always read from the target branch: a pull request that adds or edits it gets a
note, and its new entries only apply once merged, so a pull request cannot silence its own findings. Values are never
shown in reports and are masked before anything is sent to the AI review or saved.

What counts: known key formats (AWS, Google, GitHub, Slack, OpenAI `sk-`/`sk-proj-` keys, Azure storage keys, private
keys, JWTs), `Password=` in connection strings, the password of any `scheme://user:password@host` URL (MongoDB, Redis,
AMQP, PostgreSQL, SQL Server, HTTPS, …; whatever key holds it), and values of secret-like keys. In config files every
non-placeholder value of such a key counts. In source code only string literals count, and messages, labels and names
do not: a value with spaces (`"The token has expired."`), a value equal to its own key name (`Default_Pwd =
"Default_Pwd"`), or, for password keys, a route, URL or lowercase `words_joined_like_this`; other keys need a
random-looking value.

## Known limitations

- For a release branch that exists in only some repositories, references into the others are not checked.
- The dev database snapshot (`PRR_DEV_DB_CONNECTION`) mirrors develop, so it is used only for the default branch.
- Related PRs are found automatically on Azure DevOps only; on GitHub add them with `--related`.
- Renames reached through `service.Property.Method()` call chains are not detected.
- Angular URLs whose controller segment is a runtime value (`webApiUrl + route + '/X'`) link only when exactly one
  endpoint ends with that path, at reduced confidence; a break found through such a link is reported one level lower.
- Stored procedures called with SQL text held in variables (`GetDataSetAsync(sqlQuery, ...)`) are not linked to their
  C# callers, so their parameter and result-column changes fall back to a "verify" finding.

- C# analysis is syntactic: calls through untyped locals, extension methods and overloads are matched by name.
- Angular reads inside RxJS callbacks (for example inside `subscribe`) are not traced; templates and typed
  fields are.
- EF Core migration classes in the API repository are not read; the schema comes from the database repository
  and, optionally, the dev database.


## The feature list (Dependency map)

The Dependency map works on named product features ("Employee roster", "Planner dataset", "Attrition"), not on code. The
features are defined in `review-rules/features.json`: each has a name, a one-line summary, other names people use for it
(`aliases`), and the pieces of code that belong to it (`match.names` for parts of screen, API, procedure and table names,
`match.paths` for folder pieces). A part that two features match goes to the one with the longer, more specific match.

To change the list without rebuilding the image, put a `features.json` in the `.prr` folder: it is used instead of the
built-in one and is re-read when it changes. Two features are connected when one uses at least two parts of the other, or
when both lean on the same data. A search that matches no feature falls back to the closest screens, with a note.

## Dependency map and Code graph (web UI)

Two pages under **Dependencies** in the web UI (`prr ui`):

- **Dependency map, Product team**: whole features in plain words, no layers. The home page ranks every feature in
  `features.json` by how many others depend on it and draws how they connect. Pick a feature (or type to search) to see
  the features that depend on it, share parts with it or that it relies on. Add an optional description of the planned
  change and the AI says which of them it could reach (it sees feature names only, never code). The result can be
  copied as notes for the PBI.
- **Dependency map, Developers**: the code units of a feature in the six layers a request travels:
  screens → client services → API endpoints → business logic → procedures & views → tables & columns
  (`analysis/layers.py`). Select a unit to light up what breaks if it changes (above it) and what it relies on (below
  it). Select a link for its evidence: the kind of code link, sample source locations, and whether it is confirmed or
  inferred (a URL matched to a route, a name matched in dynamic SQL; shown dashed). Test classes are never drawn as
  features; the ones that use a drawn unit are listed as the tests to run. Tick what applies and copy the merge
  checklist (plain text, Markdown or CSV, with file paths). Double-click a unit to map from it.
- **Code graph**: one symbol (a table, column, endpoint, procedure, class or method) and everything connected to it,
  in the same six layers, down to the method. Symbols keep the classic shapes: a circle for the Angular app, a rounded
  square for the Web API and a diamond for the database. "Open as checklist" turns it into a Developers map.

Links like `/?map=roster`, `/?map=OrderService&mode=developer` and `/?explore=dbo.Orders` open these pages directly.

The browser tests in `tests/test_depmap_ui_e2e.py` drive both pages in headless Chrome; they need the `e2e` extra
(`pip install -e ".[e2e]"`) and are skipped without it.
