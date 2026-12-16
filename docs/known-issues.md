# PR Reviewer: known issues and fixes

*13 Nov 2026. Each issue below was reproduced with a test or a probe, and each fix was checked against the official
API documentation or common practice. **All fixes are now in `src/`**, with regression tests in
[tests/test_known_issues.py](../tests/test_known_issues.py). Full suite: **93 passed** (54 existing + 39 new). Against
the fixed code, 10 of the 12 original bug reproductions now fail as they should; the other 2 are by design (see "Fix
status").*

## Summary

| # | Issue | Impact | Confirmed by | Status |
|---|---|---|---|---|
| 1 | Secret detection reports ordinary code as a **critical** committed secret | Blocks PRs (fails the status at the default `PRR_FAIL_ON=high`) | Test, plus 400 commits of real Web API and Angular history | **Fixed**: 65 → 1 flagged files on real history; the 1 is a real finding |
| 2 | Two PRs in the **same repo** editing the **same file** → false "removed but still used" | False findings on multi-task features | Test | **Fixed** |
| 3 | PR **conflicts** with develop → develop's newer changes are reported as removed by the PR | False findings; no note explains it | Test | **Fixed**, plus a merge-conflict note |
| 4 | Inline comments land on the **wrong line** when develop has moved | Comments point at the wrong code | Test (finding on line 11; the PR's file has it on line 6) | **Fixed**: lines are translated to the PR head; Azure inline comments only inside the diff |
| 5 | Any tool error → **exit 0, nothing posted**, check stays green | PRs merge without being reviewed | Test | **Fixed**: `error` status, a "not completed" comment, pipeline warning |
| 6 | Fixed issues **never close** their inline threads | Stale active comments; blocks merges if comment resolution is required | Code reading | **Fixed** (Azure DevOps): closed as `fixed`, reopened when the issue returns |
| 7a | **Deleting** a table or stored-procedure SQL file is invisible (this is how SSDT drops objects) | Dropped table or proc still used by the API → not reported | Test (table and proc) | **Fixed**, plus one finding per dropped table instead of one per column |
| 7b | Baseline replays SQL files in **path order**, so `ALTER`s in folders before `Tables/` are undone | Low for OneView (SSDT layout); high for migration-style repos | Probe | **Fixed** as the opt-in `PRR_SQL_LAYOUT=ssdt\|migrations` |
| 8 | Name-based related-PR lookup misses `bugfix/…`, `Feature/<name>`, `AB#123` | Sibling PRs not found → false "not found" findings | Test, plus real branch names | **Fixed** (matching on work-item id), plus a note when nothing is found |
| 9 | Web UI accepts cross-site requests (no Host/Origin check, any Content-Type) | A malicious web page can start reviews with your token | Test (201 for `text/plain` from `Origin: evil.example`) | **Fixed**: 403 for other hosts, other origins and non-JSON POSTs |
| 10 | Smaller issues: test-file detection, change paging, binary downloads | Skewed risk score, PRs over 2,000 files truncated, slow fetch | Test or docs | **Fixed** (all items in section 10) |

## Fix status

| # | Where | What changed | Tests |
|---|---|---|---|
| 1 | [analysis/secrets.py](../src/pr_reviewer/analysis/secrets.py) | Code files: only string literals; name-like keys skipped; generic tokens must look random; connection-string passwords only inside literals. Config files unchanged (strict). `redact()` unchanged (broad). | `test_1_*` (18 cases) |
| 2, 3 | [builder.py](../src/pr_reviewer/builder.py) `_keep_foreign_nodes`; [engine.py](../src/pr_reviewer/analysis/engine.py) note; merge-conflict flag in `changeset.py`, `azure_devops.py`, `github.py` | Definitions the PR never had in its own base version are kept when its file is overlaid. A note names the conflicting files. | `test_2_*`, `test_3_*` (including "a real removal is still reported") |
| 4 | [builder.py](../src/pr_reviewer/builder.py) `_to_head_lines`; `FileChange.head_line` in [changeset.py](../src/pr_reviewer/analysis/changeset.py); Azure `post()` | A file built from the merged text gets its node, ref and SQL-op lines translated to the PR head once, at indexing. Azure skips inline comments outside the diff (as GitHub already did). | `test_4_*` |
| 5 | [cli.py](../src/pr_reviewer/cli.py) `_report_failure`; `post_error()` on both platforms | On a tool error: `##vso[task.logissue type=warning]` + `##vso[task.complete result=SucceededWithIssues;]` (Azure Pipelines) or `::warning::` (GitHub Actions). With `--post`, an `error` status and a "Code Review: not completed" summary comment. A failed develop fetch still fails the build, but now also tells the PR. Exit code unchanged (0, or 1 with `PRR_STRICT`). | `test_5_*` |
| 6 | [azure_devops.py](../src/pr_reviewer/platforms/azure_devops.py) `post(…, current=)`; `fingerprints()` in [report/document.py](../src/pr_reviewer/report/document.py) | Threads whose fingerprint is not in this review are set to `fixed`, and a returning issue's `fixed` or `closed` thread is set back to `active`. `wontFix` and `byDesign` are left alone. The CLI and UI pass every reported fingerprint (issues, regressions, awaiting), so lowering a severity doesn't close a thread. | `test_6_*` |
| 7a | [builder.py](../src/pr_reviewer/builder.py) `overlay_many`; [rules.py](../src/pr_reviewer/analysis/rules.py) `broken_references` | Drop operations for objects a deleted or changed SQL file no longer defines (unless another file still does); column findings folded into their dropped table. | `test_7a_*` (including "moved file is not a drop") |
| 7b | [builder.py](../src/pr_reviewer/builder.py) `sql_sort_key`; setting `PRR_SQL_LAYOUT` | `ssdt`: definition folders replayed last. `migrations`: versioned scripts in version order. `path` (default): unchanged. `.env.example` sets `ssdt` for OneView. | `test_7b_sql_layouts` |
| 8 | [azure_devops.py](../src/pr_reviewer/platforms/azure_devops.py) `work_item_ids`; [engine.py](../src/pr_reviewer/analysis/engine.py) note | Ids from `PBI/US/BUG/FEATURE/TASK/AB#` tokens, plus a bare 4–7 digit **branch segment**; PRs match when their ids overlap. A note appears when the review is waiting on companion changes and no related PR was found. | `test_8_*` |
| 9 | [ui/server.py](../src/pr_reviewer/ui/server.py) `request_problem` | Host must be localhost / 127.0.0.1 / [::1] (or `PRR_UI_ALLOWED_HOSTS`); an `Origin`, if present, must equal the Host; POSTs must be `application/json`. Refused with 403. | `test_9_ui_request_checks` (8 cases, live server) |
| 10 | `indexers/base.py`, `azure_devops.py`, `platforms/__init__.py`, `risk.py`, `engine.py`, `llm_review.py`, `graph/store.py` | Case-sensitive `…Tests.cs`; `packages/` skipped only for the API; change paging via `nextSkip`/`nextTop`; binaries and lock files not downloaded; files fetched 8 at a time; defect history from the baseline ref; OpenAI retried without `temperature`/`seed` only on a 400 about them. `INDEX_VERSION` bumped to 5 (the first index after upgrading re-parses everything once). | `test_10_*` |

**Still open, by design or out of scope:**
- **#5 with no token at all:** nothing can be posted, so the exit code is still 0. The pipeline warning still appears.
  Set `PRR_STRICT=true` to fail instead.
- **#7b default:** the default stays `path` so existing setups behave the same. **Set `PRR_SQL_LAYOUT=ssdt` in your
  `.env`** (it is in `.env.example`).
- **#6 on GitHub:** resolving review threads needs GitHub's GraphQL API. Not done; `post()` accepts `current` for parity.
- **#1 follow-ups not done:** `medium` severity for word-like config values, and a `.prr-secrets-allow` allowlist file.
- **SSDT drift rule (7b):** "release script changes a column that the `Tables/` file does not define" is not implemented.

**End-to-end check on real code:** `review-local` of the Web API branch `test/prr-detection-check` (see
`reports/test-report.md`), run offline, without the AI step, with `PRR_SQL_LAYOUT=ssdt`, over a fresh index of all three repos (6,572 files):
- **Caught:** the route rename (critical, `AuthController.cs:114`), the hardcoded key (critical, `LicenseController.cs:59`)
  and the EF column mismatch (listed under "awaiting companion changes").
- **Notes:** "reviewed as merged" and "No related pull requests were found" both appear.
- **Line numbers:** the branch is behind develop, so the review used the merged file, and the lines are still the PR's own.

**Separate from the tool:** while benchmarking #1 I found that `appsettings.json` on the Web API's `develop` branch holds
values in the exact formats of a **Google API key** and a **Google OAuth client secret**, plus 8 other secret-named settings
(`ClientSecret`, `ImportExportEncryptionKey`, `Password`, …). No values are copied here. Ask the team to confirm
whether they are live; if they are, rotate them and move them to Key Vault or user secrets.

### Recommended order
1. **#1** (secrets): small, already prototyped, and it is blocking PRs today.
2. **#5** (silent passes): a green check should mean "reviewed".
3. **#2 / #3** (attribution): already prototyped; removes a whole class of false positives.
4. **#7a** (deleted SQL files): already prototyped; this is how dropping an object looks in SSDT.
5. **#6**, **#4**, **#9**, **#8**, then #10 and #7b.

---

## How it was verified

- **Tools:** the `pr-reviewer:test` Docker image (Python 3.12, which the project requires; the host has only 3.9), with the
  current `src/` mounted read-only.
- **Existing suite:** **54 passed** before any change.
- **Reproductions:** one pytest per issue, using the project's own `ws` fixture (three throwaway git repos with a bare
  `origin`, built from `tests/fixtures/sample`). Each test asserts the *current* behaviour, so a passing test means the
  issue is confirmed. **12 / 12 passed.**
- **Prototype fixes (#1, #2, #3, #7a):** applied to a copy of `src/`, then run against the existing suite plus 8 new tests
  for the fixed behaviour: **62 / 62 passed**.
- **Real data:** read-only checks against the local OneView checkouts (branch names, SQL folder layout, and the secret
  detector run on the last 400 non-merge commits of each repo). Only counts and value *shapes* were printed, never values.

```bash
# Re-run a reproduction (from PR-Reviewer/)
docker run --rm -v "$PWD/src:/app/src:ro" -v "$PWD/tests:/app/tests:ro" -e PYTHONPATH=/app/src \
  -w /app --entrypoint pytest pr-reviewer:test -q -s tests/<file>.py
```

---

## 1. Secret detection reports ordinary code as critical

**What happens.** The generic "key = value" pattern in
[secrets.py:30](../src/pr_reviewer/analysis/secrets.py#L30) matches any variable whose name contains `token`, `password`,
`secret`, `sas` … followed by six or more characters. It cannot tell a value from an expression. Every match becomes a
**critical** `committed-secret` finding, which fails the PR status at the default `PRR_FAIL_ON=high`.

**Reproduction.** All five lines below were flagged, and a PR that only adds a small `TokenHelper.cs` got status `failed`:

```text
var token = tokenService.CreateToken(user);
this.token = response.accessToken;
const password = this.form.value.password;
var resetToken = Guid.NewGuid().ToString();
basSasUrl: environment.basSasUrl,
```

**On real history** (last 400 non-merge commits, `.cs/.ts/.json/.config`):

| Repo | Files scanned | Flagged critical today | Prototype |
|---|---|---|---|
| Web API | 860 | 34 files, 107 lines | **1 file** (`appsettings.json`, a real finding; see the Summary) |
| Angular app | 480 | 31 files, 49 lines | **0** |

The dropped detections were all code, for example `userDto.Password = Utility.ResolveClientPassword(...)`,
`const token = this.userAuthService.getParamValue('…')` and `APIKey = googleConfig?.APIKey`.

**Root cause.** The pattern was written for config files (`"Key": "value"`, `Password=...;`), but it runs on source code too.
The connection-string check ([secrets.py:38](../src/pr_reviewer/analysis/secrets.py#L38)) has the same problem:
it flags `password = this.form…` as a connection-string password.

**What the research says.** Mature scanners (gitleaks' `generic-api-key` rule, Aikido's benchmark) do three things. They
anchor generic rules on a **quoted value**. They require a minimum **Shannon entropy**. They add a **word filter**,
because entropy alone still lets through word-like names such as `auth_token`. Aikido reports that entropy-only filtering
left about 28k false positives in its benchmark, and that adding a word filter on top cut them sharply.

**Fix (prototyped).** Keep `redact()` as broad as it is: over-masking an LLM prompt is harmless. Make *detection* precise:

| Where | Rule |
|---|---|
| Config files (`.json .config .xml .yml .yaml .env .ini .properties .pubxml`) | As today: any non-placeholder value is flagged. A real passphrase can look like words, so config stays strict. |
| Source code | Only **string literals** count. Keys that *name* something (ending in `Route`, `Url`, `Prefix`, `Name`, `Header`, `Type`, …) are skipped. Generic token or key literals must **look random**: length ≥ 8, entropy ≥ 3.0, at least two of {lower, upper, digit}, and not a hyphen- or underscore-joined word. Password literals are flagged even when weak. |
| Connection strings in code | `Password=` must appear **inside a string literal**. |
| Well-known formats (AWS, GitHub, Google, Slack, OpenAI, JWT, private keys) | Unchanged: always flagged. |

```python
_CONFIG_EXT = (".json", ".config", ".xml", ".yml", ".yaml", ".env", ".ini", ".properties", ".pubxml", ".publishsettings")
_NAME_KEY = re.compile(r"(route|uri|url|path|prefix|suffix|name|header|type|endpoint|claim|scheme|field|param|"
                       r"label|placeholder|pattern|regex|message|error|key[_-]?name)$", re.IGNORECASE)

def _looks_random(v: str) -> bool:
    classes = sum(bool(re.search(rx, v)) for rx in (r"[a-z]", r"[A-Z]", r"\d"))
    return len(v) >= 8 and _entropy(v) >= 3.0 and classes >= 2 and not re.fullmatch(r"[A-Za-z]+(?:[_-][A-Za-z]+)*", v)

def _keyed_hits(line: str, path: str = "") -> list[tuple[str, str]]:
    config = not path or path.lower().endswith(_CONFIG_EXT) or "/.env" in path.lower()
    for m in _KEYED.finditer(line):
        val = m.group("val")
        if _PLACEHOLDER.match(val) or val.lower() in ("string", "boolean", "number"):
            continue
        if not config:
            if not m.group("q"):                                    # code: only string literals are values
                continue
            if _NAME_KEY.search(m.group("key").strip("\"'")):       # DefaultTokenRoute, TokenCacheKeyPrefix…
                continue
            if not re.search(r"pass|pwd", m.group("key"), re.I) and not _looks_random(val):
                continue
        out.append(...)

_CONN_IN_LITERAL = re.compile(r"""["'][^"']*\b(?:Password|Pwd)=[^;'"\s]{4,}""", re.IGNORECASE)
```

`find_committed_secrets` passes `f.path` to `_keyed_hits` and uses `_CONN_IN_LITERAL` for code files.

**Tests of the fix:** the 5 lines above, plus `var tokenType = "Bearer"` and `const TOKEN_KEY = "auth_token"`, are no longer
flagged. Still flagged: `var apiKey = "q8Zk2LmP9xR4tV7wN3"`, `var password = "Welcome1"`, a connection string with
`Password=` inside a C# literal, `API_TOKEN=…` in `.env`, `"ClientSecret": "…"` in `appsettings.json`, and a Google key in code.
The existing `test_secrets.py` still passes.

**Also worth doing.**
- Lower word-like config values (for example `"ClientSecret": "some-words-here"`) to **medium / "verify"** instead of
  critical, keeping critical for random-looking values and known formats.
- Support a `.prr-secrets-allow` file (path or regex allowlist), like gitleaks' allowlists, for deliberate test fixtures.
- Add tests that ordinary code is **not** flagged; today only true positives are tested.

---

## 2. Same-repo sibling PR editing the same file → false "removed but still used"

**What happens.** [overlay_many](../src/pr_reviewer/builder.py#L217) applies the related PRs to develop by replacing
whole files. The PR under review is then applied the same way. If the sibling and this PR both edit `OrderDto.cs`, this
PR's version of the file, which never had the sibling's additions, **replaces** the sibling's version. Everything the
sibling added to that file therefore looks "removed by this PR". If the sibling's other files use it, a
`broken-reference` finding follows.

**Reproduction.** The sibling task adds `OrderDto.Note` and sets it in `OrderService.ToDto`. This PR adds an unrelated
`OrderDto.Priority`. Result: `[medium] broken-reference: Property OrderDto.Note was removed but is still used`. In the
Angular ↔ API direction the same pattern is **critical** (cross-layer).

## 3. PR conflicts with develop → develop's changes are blamed on the PR

**What happens.** Azure's merge result (develop + PR) is only used when `mergeStatus == "succeeded"`
([azure_devops.py:58](../src/pr_reviewer/platforms/azure_devops.py#L58)). Local mode behaves the same way: `merge_text`
returns `None` on a conflict. With a conflict, the graph uses the **branch head**, which lacks everything develop added to
that file since the branch point. The "reviewed as merged" note is also not shown, so nothing tells the reader.

**Reproduction.** The PR edits the `Status` line. A teammate edits the same line on develop and also adds `Note`, used in
`OrderService`. `merged_with_target: False`, and the result is `broken-reference: OrderDto.Note was removed but is still used`.

### Fix for #2 and #3 (one change, prototyped)

The PR can only have removed a definition that **existed in its own base version** of the file (`FileChange.base_content`).
So when a file is overlaid, any definition that is in the graph's current version of that file, is **not** in the PR's
base, and is **not** in the PR's head is kept: the PR never had it, so it cannot have removed it. Real removals
(present in the PR's base, absent from its head) still disappear and are still reported.

```python
def _keep_foreign_nodes(role, ch, prev: FileFacts, f: FileFacts) -> FileFacts:
    own_base = {n.id for n in index_file(role, ch.old_path or ch.path, ch.base_content).nodes}
    have = {n.id for n in f.nodes}
    keep = {n.id for n in prev.nodes if n.id not in own_base and n.id not in have}
    if not keep:
        return f
    return FileFacts(f.repo, f.path,
                     f.nodes + [n for n in prev.nodes if n.id in keep],
                     f.edges + [e for e in prev.edges if e.src in keep or e.dst in keep],
                     f.refs + [r for r in prev.refs if r.src in keep], f.extra)

# in overlay_many, for code files:  prev = facts.get((role, ch.old_path or ch.path))
#                                    if prev and ch.base_content is not None: f = _keep_foreign_nodes(role, ch, prev, f)
```

This works at the level of the graph, so it doesn't depend on a text merge succeeding. It covers related PRs, develop moving
on, and conflicts alike.

**Tests of the fix:** reproductions 2 and 3 no longer report `Note`. A new test confirms that a **real** removal (the PR
deletes `OrderDto.Status` while develop has moved) is still reported as `broken-reference`. All 54 existing tests pass.

**Also worth doing.**
- **Conflict note:** when `mergeStatus` is `conflicts`, add a note ("This PR conflicts with develop in N file(s); resolve
  before merging"), and consider a `pending` status.
- **Text merge on conflict:** for files that don't merge cleanly, `git merge-tree --write-tree` (git ≥ 2.38) gives a proper
  merge without a work tree. It exits **0 for clean and 1 for conflicts**; don't rely on the printed "merge status" line,
  which uses the opposite convention.

---

## 4. Inline comments on the wrong line when develop has moved

**What happens.** When develop has moved, the PR graph is built from the **merged** file, so node line numbers come from
the merged text. Azure attaches inline comments to the PR's **right-hand file**, which is the branch head
([azure_devops.py:169](../src/pr_reviewer/platforms/azure_devops.py#L169)), and only checks that the file is in the PR.

**Reproduction.** Develop adds 5 comment lines at the top of `OrderDto.cs`. The PR renames `Status`. The finding is
anchored at **line 11**; in the PR's file the rename is on **line 6**.

**Fix.**
- Prefer anchors from the head: in `RuleContext.anchor` ([rules.py:97](../src/pr_reviewer/analysis/rules.py#L97)), when
  `FileChange.merged_content` is set, index `head_content` once and use the line of the node with the same id. Node ids are
  stable across versions; only the lines differ.
- When there is no node to match (for example an anchor found by text search), map the line with
  `difflib.SequenceMatcher(merged, head).get_opcodes()`.
- Before posting, check `line in f.hunk_lines`. The property already exists in `changeset.py` and is currently unused for
  Azure. If the line is not in the diff, put the item in the summary only. GitHub rejects comments outside the diff anyway.

---

## 5. Tool errors pass silently

**What happens.** [cli.py:113](../src/pr_reviewer/cli.py#L113) catches every exception, prints a message and exits **0**
unless `PRR_STRICT` is set. No comment is posted and no status is set, so the Build Validation check is green.
Causes include an expired PAT, an Azure API timeout, a failed `git fetch`, or a crash in the analysis.

**Reproduction.** `prr review <azure url> --repo webapi --gate --post` without a token → exit **0** with
"The pull request is not blocked".

**Fix (based on the Azure REST docs).**
- **Status:** post a status with state **`error`**, which is a valid `GitStatusState` (`notSet, pending, succeeded, failed,
  error, notApplicable`). Use description `PR Reviewer could not run: <short reason>` and set `targetUrl` to the pipeline
  run. Whether `error` blocks the merge stays a **branch-policy** decision: an *optional* status check keeps today's
  fail-open behaviour while still showing a red icon.
- **Comment:** post or update the summary comment with "Review not completed: <reason>", using the same marker so the next
  successful run replaces it.
- **Pipeline:** emit `##vso[task.logissue type=warning]<reason>` and `##vso[task.complete result=SucceededWithIssues;]` so
  the build shows orange instead of green.
- **Order of operations:** if the error happened *before* the platform object exists (for example, no token), the status
  can't be posted; the pipeline warning above still makes the problem visible.

---

## 6. Fixed issues never close their inline threads

**What happens.** `post()` creates threads and skips fingerprints it has already posted, but never changes a thread's
status ([azure_devops.py:169](../src/pr_reviewer/platforms/azure_devops.py#L169)). When a developer fixes an issue, the
summary updates but the inline thread stays **Active**. If the branch policy "Check for comment resolution" is on, someone
has to close the bot's comments by hand.

**Fix (Azure REST: Pull Request Threads – Update).** On every run, for each existing thread whose first comment carries a
`prr:finding:<fingerprint>` marker:
- **Gone:** if the fingerprint is not among the current findings and the thread is `active`, send
  `PATCH …/pullRequests/{id}/threads/{threadId}?api-version=7.1` with body `{"status": "fixed"}`, and optionally reply
  "Resolved in iteration N".
- **Back:** if the fingerprint is current again but the thread is `fixed` or `closed`, `PATCH` it back to `"active"`.
- **Leave human decisions alone:** don't touch threads a person has set to `wontFix` or `byDesign`.

Valid `CommentThreadStatus` values: `active, fixed, wontFix, closed, byDesign, pending, unknown`.

**Caveat:** a fingerprint includes the title (`rule|repo|file|title`). For `broken-reference`, the title contains
"renamed to X", so changing the rename target closes one thread and opens another. That's acceptable, but
`anchor_key` could be used for graph findings too.

---

## 7a. Deleting a table's or stored procedure's SQL file is invisible

**What happens.** For a PR, the schema is "develop schema + the **changed** SQL files replayed on top"
([builder.py:205](../src/pr_reviewer/builder.py#L205)). A deleted file is removed from the file facts but has nothing to
replay, so its table or procedure **stays in the schema**. In the OneView database repo (SSDT layout: 628 `CREATE TABLE`
files under `Tables/`, procs under `Stored Procedures/`), deleting the file **is how an object is dropped**.

**Reproduction.** Deleting `Tables/Orders.sql` → `dbo.orders` is still in the PR graph and there are no findings.
Deleting `Procs/usp_GetOrderSummary.sql` (still called by `OrderService.GetSummaryAsync`) → no findings.

**Fix (prototyped).** In `overlay_many`, for every deleted or changed SQL file, collect the tables and modules its
*previous* version defined and its *new* version doesn't. After all changes are applied, emit `drop_table` and
`drop_module` operations for those objects, unless another file still defines them (a moved file). Apply them first, so a
file that moved simply re-creates the object.

```python
gone = defs(prev_version) - defs(new_version)      # tables: create_table ops, modules: module ops
still = defs(all remaining SQL files)
drops = [{"op": "drop_table", "table": t} for t in gone.tables - still.tables] + \
        [{"op": "drop_module", "name": m} for m in gone.modules - still.modules]
sql_overlay.insert(0, FileFacts(DATABASE, "__removed__", extra={"ops": drops}))
```

**Tests of the fix:**
- Deleting the table → `critical: Table dbo.Orders was removed but is still used`.
- Deleting the proc → `critical: Stored procedure dbo.usp_GetOrderSummary was removed but is still used`.
- Moving `Tables/Orders.sql` to `Tables/Sales/Orders.sql` → no findings.

**Polish needed:** a dropped table currently also produces one finding per column (6 findings for `Orders`). Fold column
findings into the table finding when their table is gone.

## 7b. Baseline SQL replay order can undo migrations

**What happens.** The develop schema replays every SQL file in **path order**
([builder.py:201](../src/pr_reviewer/builder.py#L201)). An `ALTER TABLE … ADD` in `Migrations/V002.sql` runs *before*
`Tables/Orders.sql`, whose `CREATE TABLE` then replaces the table and loses the column.

**Reproduction.** Replaying `Migrations/V002.sql` (ADD Priority) and then `Tables/Orders.sql` → `Priority` is missing. In the
opposite order it is present.

**Effect on OneView: low.** The database repo is SSDT. `Tables/` is the source of truth and `Releases/` (572 one-off scripts)
sorts before it, so `Tables/` correctly wins. It **does** matter for migration-style repos, and the tests' own fixture mixes
`Migrations/` and `Tables/`.

**Fix.**
- Add `PRR_SQL_LAYOUT=ssdt|migrations`:
  - `ssdt`: build the schema from object-definition files only (`Tables/`, `Views/`, `Stored Procedures/`, `Functions/`,
    `User Defined Types/`), and analyse `Releases/` or pre/post-deploy scripts only for data-loss risks.
  - `migrations`: replay in migration-version order (`V###`, timestamp), not by folder.
- New rule for SSDT drift: a PR whose release script adds or alters a column that the table's `Tables/*.sql` file doesn't
  define gets the finding "the table definition was not updated".

---

## 8. Name-based related-PR lookup misses common branch names

**What happens.** The fallback pattern ([azure_devops.py:17](../src/pr_reviewer/platforms/azure_devops.py#L17)) needs a
prefix: `PBI-123`, `US123`, `BUG 123`.

| Branch or title | Matched |
|---|---|
| `Feature/PBI-12345/…` | yes |
| `feature/12345-add-x` | no |
| `users/jdoe/12345-add-x` | no |
| `AB#12345 Add X` (Azure's own work-item mention syntax) | no |

**Effect on OneView: medium.** Real remote branches are mostly `Feature/PBI-N/…` (about 380 in the Web API and about 300 in
the Angular app), which match. About 200 `bugfix/…`, 120 `Feature/<name>` and 160 `Cherry-Pick/…` branches don't. Cherry-picks
target release branches and are skipped anyway.

**Fix.**
- Widen the pattern: `\b(?:PBI|US|BUG|FEATURE)[-_ #]?(\d{3,})\b`, `\bAB#(\d+)\b`, and a bare id as a whole branch segment
  `(?:^|/)(\d{4,7})(?:[-_/]|$)`, accepted only on the **branch name** to avoid matching random numbers in titles.
- Rely more on work-item links than on names: Azure Repos has a built-in branch policy, **"Check for linked work items"**,
  that requires every PR to link a work item. With it, discovery doesn't depend on naming.
- When nothing is found and the review shows `unresolved-*` findings, say so in the note ("No related PRs were found;
  if this feature has a database or API PR, add it with `--related`").

---

## 9. Web UI accepts cross-site requests

**What happens.** [ui/server.py:308](../src/pr_reviewer/ui/server.py#L308) parses any POST body as JSON whatever its
`Content-Type`, and checks neither `Host` nor `Origin`. A `text/plain` POST is a CORS "simple request", so the browser
sends it without a preflight. Any page open in your browser can therefore start reviews through `localhost:8080`, using
**your** Azure token and sending code to OpenAI.

**Reproduction.** `POST /api/reviews` with `Content-Type: text/plain` and `Origin: https://evil.example` → **201 Created**.

**Fix (the same approach the MCP SDKs use for local HTTP servers).**
1. **Host allowlist:** accept only `localhost`, `127.0.0.1` and `[::1]` (with the configured port). This stops DNS
   rebinding, where an attacker's domain resolves to 127.0.0.1.
2. **Origin allowlist:** if `Origin` is present it must be `http://localhost:<port>` or `http://127.0.0.1:<port>`. A missing
   `Origin` is fine (CLI, curl).
3. **JSON only:** reject POSTs unless `Content-Type: application/json`. A cross-site page then needs a preflight, which this
   server doesn't answer.
4. **Optional:** a random token printed at start-up and stored in the page, required on POSTs.

Because the Docker setup binds `127.0.0.1:8080` and the container listens on `0.0.0.0`, check the `Host` header itself,
not the client address.

---

## 10. Smaller issues

| Issue | Evidence | Fix |
|---|---|---|
| `is_test_path` treats `GetLatest.cs`, `Contest.cs` as tests ([base.py:34](../src/pr_reviewer/indexers/base.py#L34)), which skews the "Test coverage" part of the risk score | Test: both `True` | Match case-sensitively on the original path, `[A-Za-z0-9]Tests?\.cs$`, next to the existing `.Tests/` and `tests/` folder checks |
| Iteration changes use `$top: 2000` with no paging ([azure_devops.py:53](../src/pr_reviewer/platforms/azure_devops.py#L53)) | Azure docs: default 100, **max 2000**; the response has `nextSkip` / `nextTop` (0 when there are no more) | Loop with `$skip=nextSkip` until `nextTop == 0`; warn in the notes when a PR is very large |
| Up to 3 sequential HTTP downloads per changed file, including images, lock files and other files that are never parsed ([azure_devops.py:38](../src/pr_reviewer/platforms/azure_devops.py#L38)) | Code | Skip binaries and lock files (`.png .jpg .pdf .zip .dll package-lock.json yarn.lock`…); keep config and text files for the secret scan; fetch in parallel (httpx thread pool, around 8 at a time) |
| "Defect history" reads the local checkout's `HEAD`, not develop (`commit_subjects(ref="HEAD")`) | Code | Pass the baseline ref (`origin/develop`) |
| `packages/` is in `_SKIP_DIRS` ([base.py:13](../src/pr_reviewer/indexers/base.py#L13)), so an Angular monorepo under `packages/` is never indexed | Code | Skip `packages/` only for the Web API (NuGet); for the Angular app, rely on `node_modules` |
| OpenAI call retries once on **any** error, including 401 and 429 | Code | Retry without `temperature`/`seed` only on `400 BadRequest` about unsupported parameters; back off on 429 |
| Source code is sent to OpenAI (secrets masked) | Design | Confirm data-handling approval, or set `PRR_OPENAI_BASE_URL` to an Azure OpenAI deployment inside your tenant |

---

## Behaviour checked and working as designed

- A PR that is only behind develop (clean merge) is reviewed as merged, so other people's later changes are not blamed.
  Only the conflict case (#3) and line numbers (#4) are affected.
- Gaps that already exist on develop cancel out between the two graphs.
- A cross-layer reference with no companion PR yet is marked `pending`, not reported as a defect.
- PRs into branches other than `develop` are skipped with `notApplicable`. This is intended, but it also means hotfix and
  release PRs get no review.
- The develop fetch fails closed: if it can't fetch, the review stops rather than using stale code.

## Sources

- Azure DevOps REST 7.1, Pull Request Threads – Update (thread status values):
  https://learn.microsoft.com/en-us/rest/api/azure/devops/git/pull-request-threads/update?view=azure-devops-rest-7.1
- Azure DevOps REST 7.1, Pull Request Statuses – Create (`GitStatusState`, including `error`):
  https://learn.microsoft.com/en-us/rest/api/azure/devops/git/pull-request-statuses/create?view=azure-devops-rest-7.1
- Azure DevOps REST 7.1, Pull Request Iteration Changes – Get (`$top` max 2000, `nextSkip` / `nextTop`):
  https://learn.microsoft.com/en-us/rest/api/azure/devops/git/pull-request-iteration-changes/get?view=azure-devops-rest-7.1
- Generic-secret detection (entropy and word filters): https://aikido.dev/blog/token-efficiency-secrets-scan,
  https://lookingatcomputer.substack.com/p/rare-not-random, gitleaks: https://github.com/gitleaks/gitleaks
- Host and Origin validation against DNS rebinding and CSRF:
  https://github.com/nccgroup/singularity/wiki/Preventing-DNS-Rebinding-Attacks,
  https://ts.sdk.modelcontextprotocol.io/v2/api/@modelcontextprotocol/express/middleware/hostHeaderValidation.html
- `git merge-tree --write-tree` exit codes: https://git-scm.com/docs/git-merge-tree
