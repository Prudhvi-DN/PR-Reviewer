# PR Reviewer test branches

Nine local branches across the three OneView repos, all created from the latest `origin/develop` on 2026-12-01. Six
of them each make one deliberate breaking change. The other three make up one new feature spread across the
Angular app, the Web API and the database, where everything matches (the happy path). All of them start with
`test/prr/`, and they exist **only on this machine**: nothing was pushed.

| Repo | Folder |
|---|---|
| Angular app | `~/Desktop/15233/Datanitiv.OneView.WebAPP` |
| Web API | `~/Desktop/15233/Datanitiv.OneView.WebAPI` |
| Database | `~/Desktop/15233/Databaseapp` |

The "Expected" column is what the reviewer actually reported for each branch on 2026-12-01, run with
`--offline` and before the AI review became mandatory (graph findings only).

## 1. Run them locally

From the PR-Reviewer folder (with the `.env` that points at the three repos):

```bash
prr review-local --repo webapi --head test/prr/PBI-990501-dto-type-change
```

Add `--format html --out report.html` to get a report you can open in a browser.

### Breaking changes, one repo each

| # | Repo | Branch | What the branch changes | Expected | What to check |
|---|---|---|---|---|---|
| 1 | webapi | `test/prr/PBI-990501-dto-type-change` | `FormulaViewModel.Version`: `int` → `string` | **Changes required**, high `dto-type-change` | "API contract change: … Version type: int → string", pointing at the Angular model `formula.model.ts:8` (`version: number`, now an incompatible type) |
| 2 | webapi | `test/prr/PBI-990502-endpoint-new-required-param` | `GET api/AcfdFieldDefinition/stats` gets a new required `[FromQuery] int planId` | **Changes required**, high `endpoint-contract-change` | "Endpoint … /stats changed its contract", where the caller is `acfd-master.service.ts:23`, which doesn't send `planId` |
| 3 | webapi | `test/prr/PBI-990503-enum-value-removed` | Enum `DlvGrain` loses `Month` | **Changes required**, high `enum-change` | "Enum DlvGrain values removed: Month", listing `DlvPeriodDto.Grain` and `DlvCalculationService` (which still uses `DlvGrain.Month`) |
| 4 | database | `test/prr/PBI-990601-not-null-column-no-default` | `App.CpAttritionType` gets `[Code] NVARCHAR(20) NOT NULL` with no default | **Changes required**, high `db-not-null-add` | "NOT NULL column … Code added without a DEFAULT": the deployment fails if the table has rows, and the EF entity `CpAttritionType` has no property for the new column |
| 5 | database | `test/prr/PBI-990602-column-narrowed` | `App.CpAttritionSubType.Description`: `NVARCHAR(500)` → `NVARCHAR(100)` | **Changes required**, high `db-type-change` | "type change: NVARCHAR(500) → NVARCHAR(100)": existing longer values would be truncated or fail, and the EF property `CpAttritionSubType.Description` is listed |
| 6 | database | `test/prr/PBI-990603-release-script-drops-column` | New script `Releases/1_36/990603_PRR_Test_CpEventTags_Cleanup.sql` drops `App.CpEventTags.Description`. The table's definition file is **not** changed | **Review recommended**, medium `db-script-data-loss` | "Deployment script drops column … Description". The definition file still has the column, so only the script would lose data in production. It's shown as "to verify", not as a blocker |

### One feature across three repos, all consistent (PBI-990800, "shift swap requests")

All three repos have a branch with the same name, `test/prr/PBI-990800-shift-swap-requests`:

- **Database:** table `App.PrrShiftSwapRequest`, plus procs `App.PrrGetShiftSwapRequests` and `App.PrrCreateShiftSwapRequest`.
- **Web API:** `PrrShiftSwapController` with `GET List/{userId}` and `POST Create`, each calling its proc, plus the DTOs.
- **Angular app:** `prr-shift-swap.service.ts`, calling both endpoints with models that match the DTOs.

Set `F=test/prr/PBI-990800-shift-swap-requests` in your shell first.

| # | Command | Expected | What to check |
|---|---|---|---|
| 7a | `prr review-local --repo database --head $F` | **No blocking issues** | New objects only |
| 7b | `prr review-local --repo webapi --head $F` | **Awaiting companion changes** | Both procs "do not exist", shown as waiting on the database PR, not as defects |
| 7c | `prr review-local --repo webapi --head $F --with database=$F` | **No blocking issues** | The procs resolve. **Merge order:** Database first |
| 7d | `prr review-local --repo webapp --head $F` | **Awaiting companion changes** | Both calls (`List`, `Create`) are waiting on the API |
| 7e | `prr review-local --repo webapp --head $F --with webapi=$F --with database=$F` | **No blocking issues** | Both calls resolve. **Merge order:** Web API first |
| 7f | `prr review-local --repo webapi --head $F --with webapp=$F --with database=$F` | **No blocking issues** | No "Related Angular app PR needs …" items, because the App asks for nothing the API lacks |

## 2. End to end on Azure DevOps

Push the branches and open PRs into `develop`. **This is your step: it publishes the branches to the team's remote.**

```bash
git -C ~/Desktop/15233/Datanitiv.OneView.WebAPI push origin test/prr/PBI-990501-dto-type-change
```

| Scenario | Do | What to check on the PR |
|---|---|---|
| Breaking change | PR for any of #1–#5 | Summary comment (created **closed**). An inline comment on the changed line. Status `pr-reviewer/risk` = failed |
| Verify-only | PR for #6 | Status passes. The finding sits under "To verify", not as a blocker |
| Fix and re-push | On #1, change `Version` back to `int` and push | The inline thread closes as **fixed** and the status turns green on the new push |
| Companion: App first | Link the three PBI-990800 PRs to **one work item**. Raise **only the App PR** | Verdict "Awaiting companion changes", status `pending` |
| Auto re-review | Raise the API PR, then the DB PR | After each pipeline run, the App PR's comment updates by itself ("Re-reviewed automatically because related pull request #… was updated"). Once all three PRs are open, the App PR shows **No blocking issues** and its status turns green, with nobody re-queuing it |
| Approval kept | Approve the App PR, then push a small change to the API PR | The App PR keeps its approval. Only its comment and `pr-reviewer/risk` status are refreshed |
| Merge order | Look at the App and API PRs | "Merge order": DB → API → App |
| Permissions | Pipeline log of the API PR | `re-reviewed related #…` for each sibling. "could not be re-reviewed … 403" means the build identity lacks *Contribute to pull requests* on that repo |

## 3. Clean up

These commands only remove the local `test/prr/*` branches:

```bash
git -C ~/Desktop/15233/Datanitiv.OneView.WebAPI for-each-ref --format='%(refname:short)' 'refs/heads/test/prr/' | xargs -n1 git -C ~/Desktop/15233/Datanitiv.OneView.WebAPI branch -D
```

```bash
git -C ~/Desktop/15233/Datanitiv.OneView.WebAPP for-each-ref --format='%(refname:short)' 'refs/heads/test/prr/' | xargs -n1 git -C ~/Desktop/15233/Datanitiv.OneView.WebAPP branch -D
```

```bash
git -C ~/Desktop/15233/Databaseapp for-each-ref --format='%(refname:short)' 'refs/heads/test/prr/' | xargs -n1 git -C ~/Desktop/15233/Databaseapp branch -D
```

If you pushed any, delete them on the remote too, and abandon their PRs.
