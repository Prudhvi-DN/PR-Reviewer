# Run PR Reviewer on the in-house server

Goal: every pull request is reviewed automatically, with nobody starting anything by hand.

## How it works

```
PR created or updated  →  Azure DevOps starts the PR pipeline (branch policy)
                       →  the job runs on YOUR server (self-hosted agent)
                       →  the job runs the PR Reviewer container
                       →  the container reads the PR through the Azure DevOps API
                       →  it posts the comment and the pr-reviewer/risk status on the PR
```

- There is no webhook and no service to keep listening. Azure starts the job, and the job calls back.
- The agent connects **outward** to `dev.azure.com` over HTTPS. No inbound port has to be opened.
- The container uses the pipeline's built-in token, so no personal access token is needed for reviews.
- A build after a merge refreshes that branch's graph. The first review of a branch builds the graph itself, so nothing
  has to be primed by hand.

## What the server needs

- Linux with Docker and git. Docker must be usable by the agent's user.
- A network route to `dev.azure.com` and to `api.openai.com`.
- Disk: about 0.5 GB for the image, plus about 110 MB for each target branch's graph (develop, release/…).
- One agent. A single agent runs reviews one at a time, which keeps the shared graph cache safe.

## One-time setup

Do these once. After that it runs by itself.

0. **Check the server.** Copy [deploy/preflight.sh](../deploy/preflight.sh) to it and run `bash preflight.sh` as the user
   the agent will run as. It checks Linux, git, Docker permission, memory, disk, the cache folder, and outbound access to
   `dev.azure.com` and `api.openai.com`. It changes nothing. Fix any FAIL before going on.

1. **Agent pool.** Azure DevOps, Organization settings, Agent pools: create a pool, for example `PRR-OnPrem`.
2. **Install one agent on the server.** In the pool, choose "New agent" and follow the Linux commands it shows. The
   usual shape is below; check it against what Azure DevOps shows you.
   ```bash
   ./config.sh --unattended --url https://dev.azure.com/datanitiv --auth pat --token <PAT> \
               --pool PRR-OnPrem --agent prr-agent-1 --acceptTeeEula
   sudo ./svc.sh install      # runs the agent as a service, so it starts again after a reboot
   sudo ./svc.sh start
   ```
   The PAT is only for registering the agent (scope: Agent Pools, Read and manage). Note its expiry date.
   The agent's user must be allowed to use Docker: `sudo usermod -aG docker <agent-user>`, then log in again.
3. **Cache folder on the server.**
   ```bash
   sudo mkdir -p /var/lib/prr-cache && sudo chown <agent-user> /var/lib/prr-cache
   ```
4. **Put the tool in Azure Repos.** The pipeline template lives in the tool's repository, so that repository must exist
   in the project. Push this folder to it (branch `main`).
5. **Variable group `pr-reviewer`** (Pipelines, Library):
   - `OPENAI_API_KEY` (secret) and `PRR_OPENAI_MODEL` (`gpt-5.4-mini`).
   - `PRR_REPO_MAP`: `webapp=Datanitiv.OneView.WebAPP,webapi=Datanitiv.OneView.WebAPI,database=Datanitiv.OneView.Database.App`
   - Optional: `PRR_TARGET_BRANCHES` (default `develop,release/*,hotfix/*`; `*` means every branch), `PRR_STRICT`.
6. **Pipelines.** Copy [azure-pipelines.selfhosted.example.yml](../pipelines/azure/azure-pipelines.selfhosted.example.yml)
   into each of the three repos, fix the tool repo's name in it, and create a pipeline from it in each repo.
7. **Permissions.** Project settings, Repositories, Security: the project's Build Service needs
   "Contribute to pull requests" on each of the three repos, and Read on the other two. For related-PR lookup it also needs
   permission to read work items.
8. **Branch policy.** For each repo, on `develop`, `release/*` and `hotfix/*`: add the pipeline as a **Build Validation**
   policy and set the build expiration to "Immediately when the branch is updated". That re-reviews a PR when
   someone else merges into its target branch.
9. **Required status.** Add `pr-reviewer/risk` as a required status on those branches, so a failed review blocks the merge.
10. **Check it.** Raise a small test PR. The first review of a branch builds that branch's graph and takes longer; after that
    a review takes about half a minute. You should see the comment and the status.

## What then happens without anyone

| Event | What runs |
|---|---|
| A PR is created or pushed to | A review: comment, inline comments on high and critical lines, status |
| Someone merges into the PR's target branch | The PR is reviewed again (build expiration) |
| A PR is merged | A build refreshes that branch's graph |
| One PR of a feature changes | Its sibling PRs are re-reviewed (linked work item) |
| The tool fails | The PR gets an `error` status and a "Review not completed" comment |

## Upkeep

- **Agent token expiry.** Put the PAT's expiry in a calendar. An expired PAT only stops *new* registration; an already
  configured agent keeps working.
- **Disk.** Run `docker image prune -f` now and then, for example weekly from cron.
- **Updating the tool.** Push to `main` of the tool repo. The next run builds the new image.
- **Health check.** `docker run --rm pr-reviewer:ci doctor` prints what the tool can see.

## If something does not appear on a PR

| Symptom | Likely cause |
|---|---|
| No comment, no status | The Build Validation policy is missing, or no agent in the pool is online |
| Status `error`, "Review not completed" | Open the pipeline run log. Common causes: `OPENAI_API_KEY` missing, no route to OpenAI, a repo not cloned |
| Comment appears but no inline comments | The Build Service lacks "Contribute to pull requests" on that repo |
| "Related pull requests could not be found through work items" in the notes | The token cannot read work items |
| A PR into some branch is skipped | `PRR_TARGET_BRANCHES` does not list that branch |
