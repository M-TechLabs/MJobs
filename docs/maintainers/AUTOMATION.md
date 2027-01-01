# GitHub automation and integration policy

## What runs

| Gate | Trigger | Evidence |
|---|---|---|
| CI - fast (`CI / required`) | PR, `merge_group` and main | Unit tests, Vitest/TypeScript/build, public workflow policy, documentation build and canonical validators. |
| Integration | `merge_group`, nightly at 03:17 UTC, and manual | All Python integration files across eight isolated shards with disposable PostgreSQL/Redis and explicit guarded recovery database. Pull requests do not run it. |
| Connected acceptance (Disposable Compose) | `merge_group`, manual, weekly | Existing controlled Compose, mock ATS, browser journey and restart/persistence checks. Pull requests do not run it. |
| Scoring acceptance, AI task settings acceptance, Codespaces, Fleet control | `merge_group` and manual/schedule/push as configured | Specialized browser/Windows/devcontainer acceptance; never triggered by pull-request audit labels. |
| Browser regression | Manual/twice weekly | Every browser test file assigned to one of four disjoint shards. Known failures stay failures. |
| Secret scan | PR, `merge_group`, main, weekly | Checksum-verified scanner over reviewed history with narrow reviewed fingerprints. Stays a light PR gate and remains part of `CI / required`. |
| Dependency review | PR (non-draft) and `merge_group` | New high/critical dependency vulnerabilities block the check. |
| DeepSeek first-pass review | PR after exact-head GO (same-repository only) | Comment-only automatic first pass; not part of CI / required and never an approval. |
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

**Actual (live since the 2026-12-18 ruleset switch):** GitHub Actions are enabled. The active ruleset `MJobs verified pull-request integration` requires exactly one status check, **CI / required**, with resolved review threads, the PR requirement and no bypass; its ALLGREEN merge queue is active and configured for up to five entries to build and merge. The `main history safety` ruleset blocks deletion and non-fast-forward updates. `MJobs / local change validation` is retired as the required status. Verify live rules read-only before relying on this text.

**Historical (superseded):** earlier text required `CI / required` and five exact-head Actions checks. Those statements are not current requirements. Required gates still must run successfully before they are relied on, and a skipped, failed or cancelled sub-job cannot pass a required check. Full browser tests remain separately visible until their known product failures are fixed.

## Merge gate: CI / required and merge queue

Workflow side: CI, Integration, Disposable Compose, Dependencies and Secret scan keep active `merge_group` triggers. Pull requests run only the light CI-fast gates, dependency review and secret scan; **CI / required** reports light readiness with heavy validation deliberately deferred to the merge queue. Heavy integration and Compose jobs never activate on pull-request events or `audit-go` label changes. Every merge group, including documentation-only groups, runs full validation and requires successful heavy gates; failure, cancellation or a missing gate fails. Draft/docs-only PRs retain fast-job scoping. Specialized acceptance workflows also run from `merge_group` (plus their non-PR schedules/dispatch) and never from PR audit labels. Superseded PR runs cancel in per-PR groups; non-PR groups include the run ID and never cancel merge groups.

On main, CI / required and Secret scan run on push; Integration runs on merge groups, manual dispatch and nightly at 03:17 UTC. The deployment-candidate check waits only for the exact-SHA main checks that run on push. Nightly Integration detects post-merge regressions on its next run; release readiness requires an exact-head successful Integration run and does not reuse an older nightly result. CI tokens remain read-only (the aggregate job needs only `contents: read`). Verification-only documentation comments use manual dispatch on trusted main and are comment-only; they check the light PR gates (`CI / required`, dependency review and secret scan) that actually run on pull requests.

PRs become eligible for native auto-merge after an independent non-author review GO on the exact head (DeepSeek Flash High, comment-only) with no unresolved threads. PRs update with `main` only on a reported merge conflict. Workflow changes never edit rulesets, settings or secrets.

**Automatic DeepSeek first-pass review (change 9, approved 2026-12-18):** `.github/workflows/deepseek-pr-review.yml` runs on `pull_request` only (never `pull_request_target`), for same-repository PRs only, with `contents: read` and `pull-requests: write`. It runs trusted reviewer code from the default branch (`tools/ci/deepseek_pr_review.py`, stdlib only), reads the PR through the API, and creates or updates one marked PR comment using the `DEEPSEEK_API_KEY` repository secret. It never approves, labels, merges or sets a status, is not part of CI / required, and skips cleanly for forks, bots or a missing key. The workflow passes the required `DEEPSEEK_REVIEW_MODEL` repository variable (owner-verified as `deepseek-flash`; `deepseek-v4-flash` was not a valid API model id) with reasoning effort `high`; when the variable is unset or empty the script fails the check clearly with no API call and no guessed fallback. The comment is a non-author first pass and never replaces independent review or owner approval. `tools/ci/check_repository.py` allows `pull-requests: write` for this one job only.

The workflow runs only after coordinator-issued exact-head `audit-go:<full SHA>` authorization, including reevaluation on labeled/unlabeled events. It uses per-PR concurrency with cancellation of superseded PR runs, replacing the former global serial group. There is no cross-PR provider semaphore; the coordinator must bound GO issuance to hosted-job and provider capacity and must not issue concurrent GO labels beyond those limits. This automatic first pass cannot establish the initial independent GO. Each run makes one review call with bounded retries (default 3 attempts; exponential backoff with jitter from 2 seconds up to 30 seconds; `Retry-After` honored; 420-second total cap for the DeepSeek call). HTTP 429, 5xx, timeouts/network errors, and empty or unreadable HTTP 200 responses are retried; other 4xx responses are not, apart from one compatibility request without `reasoning_effort` after HTTP 400. Every DeepSeek response logs `finish_reason` and whether `reasoning_content` is present plus content/reasoning lengths only, never content; when `finish_reason` is `length` the script raises `max_tokens` (default 16384, doubling up to a 32768 ceiling, configurable; the workflow passes 16384/32768) and retries instead of repeating the same request. Token-budget overrides must be integers in 256..32768 with the starting value not above the ceiling; invalid or over-ceiling values fail the check clearly with no API request. If no review is produced after retries, the script posts a sanitized failure comment naming the cause (status code, empty/unreadable content or truncation) and exits non-zero, so an empty response fails the job rather than reporting green. Workers must not change repository settings, secrets or variables themselves.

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

**Code state (comment-only):** `verified-review.yml` runs only on manual `workflow_dispatch` with a required PR number, in the canonical repository on `refs/heads/main`. Its concurrency group uses that input PR number, with cancellation disabled. Workflow completion, PR push and merge-group events do not trigger it, so it adds no automatic pre-GO runner family. The trusted `tools/ci/verified_review.cjs` script checks the dispatch actor, retrieves PR eligibility through the GitHub API, and rechecks the listed exact-head light PR gates before posting one identified bot comment for an owner-authored, same-repository documentation-only PR. A maintainer may dispatch again after pending checks finish. The checker rejects drafts, deleted files, foreign authors/forks, changed heads, incomplete listings, workflow/source/requirement/license edits and unresolved requested changes. Refusals write nothing to the PR. The script retains legacy workflow-run handler tests, but the workflow does not subscribe to that event.

The deterministic rejection tests in `tests/ci/verified_review.test.cjs` cover the current code. An automated pass is never evidence that all application acceptance criteria are satisfied.

## Python and runtime dependency maintenance

`requirements.txt` is the single authoritative set of pinned application versions. `requirements.lock` is a backward-compatible `-r requirements.txt` entry point, not another copy. Docker and CI include/cache the authoritative file. Dependency comparisons and the GPU-independence guard follow bounded checkout-local includes, so identical wrappers cannot conceal different pins. `.python-version` records Python 3.12. Docker major-version updates are held for intentional runtime compatibility work; patch/minor updates remain enabled.

`Start-CodexSprint.ps1` now previews the exact effective invocation without starting Codex. `-Run -Resume` resumes the stored goal/verification contract rather than reloading a possibly changed prompt. `-Status` only reads progress. No model loop was launched during verification.
