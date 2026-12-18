# GitHub automation and integration policy

## What runs

| Gate | Trigger | Evidence |
|---|---|---|
| CI - fast (`CI / required`) | PR, merge queue and main | Unit tests, Vitest/TypeScript/build, public workflow policy, documentation build and canonical validators. |
| Integration | PR, merge queue and main | All Python integration files across eight isolated shards (docs-only changes skip them) with disposable PostgreSQL/Redis and explicit guarded recovery database. |
| Connected acceptance (Disposable Compose) | PR, merge queue, manual, weekly | Existing controlled Compose, mock ATS, browser journey and restart/persistence checks. |
| Browser regression | Manual/twice weekly | Every browser test file assigned to one of four disjoint shards. Known failures stay failures. |
| Secret scan | PR, merge queue, main, weekly | Checksum-verified scanner over reviewed history with narrow reviewed fingerprints. |
| Dependency review | PR and merge queue | New high/critical dependency vulnerabilities block the check. |
| CodeQL | GitHub-managed | Python, JavaScript/TypeScript and Actions analysis. Open findings still need triage. |
| Documentation site | Main/manual | Curated static docs only; no runtime databases, private logs or applicant data. |
| Release validation | Manual/version tag | Guarded source revision, tests, image build and provenance-ready publication policy. |

All third-party actions are pinned to commit SHAs. Defaults are `contents: read`; only trusted publication jobs may request narrowly scoped additional permissions. Superseded PR runs are cancelled, jobs have explicit timeouts, and test reports have short retention. Required check names remain stable.

## Publication capacity and execution capacity

The [PR publication policy](../PR_PUBLICATION_POLICY.md) defaults to 64 concurrently
open development PRs, including drafts, with a configurable soft warning. Only
authenticated dependency automation is excluded. Use the read-only live queue
preflight; report unknown authorship/category, backlog, conflicts and exact-head CI.
The 64 publication slots are independent of expensive CI capacity. Aim for 4–6
expensive jobs where supported; existing per-run matrices and workflow/PR concurrency
groups do not enforce an aggregate repository semaphore. Preserve all required and
security checks, unrelated runs, billing and runner configuration. One integration
owner still serializes protected integration after applicable authorization.

## Native merge gate

Use short-lived PRs. Do not create a workflow that approves its own changes. Automatic successful checks are not a human review, license audit or whole-product PASS. Keep an audit trail of maintainer-authorized integration and exact tested revision.

**Actual (live, read-only check on 17 Dec 2026, before the target switch below):** GitHub Actions are enabled for all actions. The active ruleset `MJobs verified pull-request integration` requires exactly one status check, `MJobs / local change validation`, with strict up-to-date checks, resolved review threads and `required_approving_review_count: 0`. The `main history safety` ruleset blocks deletion and non-fast-forward updates. Workflow results are non-blocking under [PR publication policy](../PR_PUBLICATION_POLICY.md).

**Historical (superseded):** earlier text required `CI / required` and five exact-head Actions checks. Those statements are not current requirements. Required gates still must run successfully before they are relied on, and a skipped, failed or cancelled sub-job cannot pass a required check. Full browser tests remain separately visible until their known product failures are fixed.

## Target merge gate: CI / required plus merge queue

Approved 2026-12-18 for `MulattoTech/MJobs`. The workflow side lands in this repository: CI, Integration, Disposable Compose, Dependencies and Secret scan run on `merge_group`; **CI / required** aggregates the local jobs and waits for the sibling hosted gates on the exact head (success or a legitimate documentation-only skip passes; failure, cancellation or a missing gate fails); superseded PR runs are cancelled while push-to-main and merge-queue runs never are. The token stays read-only (`checks: read` only on the aggregate job) and `verified-review` stays comment-only on its trusted-main trigger.

The ruleset switch is done by the ruleset owner (MWorker) after merge and is not made by workflow changes: require only `CI / required`, enable merge queue and drop strict up-to-date, keep resolved review threads, the PR requirement, no-bypass, deletion and force-push protections, and retire `MJobs / local change validation` as the required status. PRs become eligible for native auto-merge after an independent non-author review GO (DeepSeek Flash High, comment-only) with no unresolved threads. Interim: since 2026-12-18 the strict up-to-date rule is off until the merge queue is enabled (the other "Native merge gate" settings still apply); PRs update only on a reported merge conflict.

## Projects and issues

The public Project mirrors issue priority, area, category and recorded acceptance. `tools/maintenance/sync_project.py --apply` updates it with the existing local GitHub login. Call it after meaningful accepted batches, not after every commit. The matrices remain acceptance authorities; moving a card cannot make a feature PASS.

No broad personal token is copied into repository secrets. Project background syncing requiring a dedicated scoped credential is not silently enabled. GitHub's built-in project views can filter Priority, Area and Acceptance without creating a duplicate issue system.

## Dependency practice

Group minor/patch updates weekly and cap concurrent PRs. Keep major updates separately reviewable. Run real gates before merging. Dependency alerts, source-code alerts and secret scanning are distinct checks. A green CodeQL job may still contain security alerts.

## Troubleshooting and measurements

Use `gh pr checks <number>` and `gh run view <run> --log-failed` for the exact candidate. Record workflow, run, attempt and source SHA; do not combine unrelated failure tails. Inspect test artifacts for counts/skips. Track turnaround time, repeated flaky tests, open high-severity findings, and actual P0/P1 acceptance rather than commit volume.


## Verification-only documentation comments

`verified-review.yml` posts an explicitly identified bot comment. It never approves, is not a review, and is not a human, code or security review. It runs only trusted `main` policy, never PR code or downloaded artifacts.

**Standing policy (approved by Dylan, 17 Dec 2026, in effect now):** verification review automation is comment-only. It posts identified comments and nothing else. It never approves, merges, labels, changes required checks or settings, and never receives secrets or write tokens from PR code. Its output is never human review, approval, or a required status. No workflow merge timing changes this rule.

**Code state (comment-only, as of PR #1705):** `verified-review.yml` runs `tools/ci/verified_review.cjs`, which posts one identified bot comment for owner-authored, same-repository documentation-only PRs after the five listed Actions workflows (CI - fast, Integration, Connected acceptance, Dependency review, Secret scan) succeed for that exact head. It submits no review and no approval. It rechecks on `workflow_run` and on manual dispatch with a PR number, and rejects drafts, deleted files, foreign authors/forks, changed heads, incomplete listings, workflow/source/requirement/license edits and unresolved requested changes. Refusals write nothing to the PR. Until #1705 merges, `main` still carries the earlier APPROVE behaviour, which is not approval and must not be cited as one.

The deterministic rejection tests in `tests/ci/verified_review.test.cjs` cover the current code. An automated pass is never evidence that all application acceptance criteria are satisfied.

## Python and runtime dependency maintenance

`requirements.txt` is the single authoritative set of pinned application versions. `requirements.lock` is a backward-compatible `-r requirements.txt` entry point, not another copy. Docker and CI include/cache the authoritative file. Dependency comparisons and the GPU-independence guard follow bounded checkout-local includes, so identical wrappers cannot conceal different pins. `.python-version` records Python 3.12. Docker major-version updates are held for intentional runtime compatibility work; patch/minor updates remain enabled.

`Start-CodexSprint.ps1` now previews the exact effective invocation without starting Codex. `-Run -Resume` resumes the stored goal/verification contract rather than reloading a possibly changed prompt. `-Status` only reads progress. No model loop was launched during verification.
