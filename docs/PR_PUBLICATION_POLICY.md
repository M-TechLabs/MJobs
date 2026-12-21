# MJobs PR publication policy

`planning/PR_QUEUE.json` policy is authoritative for publication capacity. Its
schema remains version 1, `max_active_prs` remains a positive integer, and historical
`items` retain their original meaning. Default: **64 concurrently OPEN development
PRs**, including drafts. Merged/closed PRs do not count. Draft is a separate state,
not a category or an exemption. Integration stays serialized under one owner;
publication permission does not authorize merging.

Drafts count toward the limit because `tools.verification.pr_queue` counts every
open development PR and does not separate drafts. The limit was raised from 32 to
64 instead of excluding drafts; excluding drafts needs a reviewed change to the
queue tool.

`capacity_behavior: warn` reports WARNING when current/projected capacity reaches
64 and allows an otherwise qualified, authorized candidate above it. `block` allows
a candidate bringing the count to 64, but refuses one bringing it above 64. Change
the positive integer or behavior only through reviewed policy. Legacy policies
without `capacity_behavior` retain hard-cap behavior. Neither mode permits empty
PRs, duplicate work, unowned changes or an unlimited publication loop. A warning
requires a backlog/CI/conflict report and an explicit bounded publication scope.

## Publish as you go

1. **Draft PR by default.** After its first commit passes the affected local checks,
   an authorized author worker pushes its feature branch and opens a draft PR against
   `main`, then keeps pushing to that PR. Pushing a feature branch and opening or
   updating a draft PR is not integration and needs no separate approval. Merging
   stays with the integration owner.
2. **Done means an open PR or a verdict.** A worker is not done until its change has
   an open PR, or it reports an explicit "nothing to ship" verdict with the reason.
   The worker owns its PR until it is ready to merge: checks green and review asks
   answered. It marks the PR ready for review when local checks pass.
3. **Clean up after merge.** After a merge is verified on `main`, the owning worktree
   and local branch are removed. Unmerged or dirty work is never removed without a
   verified recovery copy.
4. **Stale drafts.** A draft with no push for 7 days is flagged by the owner for close
   or resume. Drafts count toward capacity (see above).
5. **Issues.** PR bodies use `Refs #N`, never `Closes #N`, `Fixes #N` or `Resolves #N`.
   Only the integration owner closes an issue, and only with complete acceptance
   evidence. Project board meaning: draft PR = In Progress; ready PR = In Review;
   merged but not yet proven = Verification; closed with evidence = Done.
6. **GitHub Actions and the merge gate.** Actions is enabled. The gating workflows
   (CI, Integration, Disposable Compose, Dependencies, Secret scan) keep `merge_group`
   triggers, and **CI / required** aggregates them. The ruleset was switched on
   2026-12-18: **CI / required** is the single required status and the owner-operated
   **MJobs / local change validation** status is retired as the required gate. GitHub
   merge queue is enabled (see the live merge gate below).
7. **Independent review.** Review is by a reviewer who did not author the change.
   DeepSeek Flash High is the only approved hosted AI reviewer (an approved exception)
   and may run in parallel with an optional Codex or Claude reviewer. No other paid
   hosted review is used. Security or data-integrity changes get a second independent
   reviewer. Review automation is comment-only, as Dylan approved: it never approves,
   merges, labels, changes required checks or settings, and never receives secrets or
   write tokens from PR code. This standing rule does not depend on any workflow
   change landing. Secret-scan results are reported redacted. An automated AI review
   comment is never human review or approval, and neither is a status check.
   **Change-9 exception (approved 2026-12-18):** the automatic DeepSeek first-pass PR
   review workflow (`.github/workflows/deepseek-pr-review.yml`, script
   `tools/ci/deepseek_pr_review.py`) is allowed. It is comment-only, runs on
   `pull_request` only for same-repository PRs (fork PRs never receive the secret),
   never approves, labels, merges or sets a status, is not part of **CI / required**,
   and does not replace independent non-author review, owner approval or required
   checks. `DEEPSEEK_REVIEW_MODEL` is a required repository variable holding a
   verified API model ID (the owner verified `deepseek-flash` against the provider's
   model list on 2026-12-19; `deepseek-v4-flash` was not a valid model ID) with
   reasoning effort `high`; the workflow passes `vars.DEEPSEEK_REVIEW_MODEL`, and when
   it is unset or empty the script fails clearly with a non-zero exit instead of using
   an unverified fallback. Changing repository variables is owner-only and is never
   done by the workflow or a worker. A missing `DEEPSEEK_API_KEY` is a clean skip. The workflow uses one
   workflow-level concurrency group (`deepseek-first-pass-review-global`,
   `cancel-in-progress: false`) shared by all PR runs, so GitHub keeps at most one
   running and one pending review and a PR burst is serialized rather than running in
   parallel (an older pending run is replaced by a newer one). Each run makes one
   review call with bounded retries: default 3 attempts, exponential backoff with jitter
   from a 2-second base capped at 30 seconds, `Retry-After` honored when present, and a
   420-second total DeepSeek time cap (configurable by environment for tests). Only HTTP
   429, 5xx, timeouts/network errors, and empty or unreadable HTTP 200 responses are
   retried (plus one compatibility request without `reasoning_effort` after HTTP 400);
   other 4xx responses fail immediately. Every DeepSeek response logs `finish_reason`
   and whether `reasoning_content` is present plus content/reasoning lengths only,
   never content; when `finish_reason` is `length` the script raises `max_tokens`
   (default 16384, doubling up to a 32768 ceiling, configurable; the workflow passes
   16384/32768, and invalid or over-32768 overrides fail the check clearly without
   an API request) and retries instead of repeating the same request. After retries
   are exhausted the script still posts
   one sanitized failure comment stating the sanitized cause (status code,
   empty/unreadable content or truncation), then exits non-zero so the job fails
   instead of reporting a misleading green check. It keeps the same comment-only
   permissions and triggers.

## Read-only preflight and classification

Run from the repository root using cached Python and authenticated GitHub CLI:

```powershell
python -m tools.verification.pr_queue --live
python -m tools.verification.pr_queue --live --metadata <reviewed-metadata.json> --candidate <reviewed-evidence.json>
```

This queries **all pages** of `GET /repos/MulattoTech/MJobs/pulls?state=open` through
`gh api --hostname github.com`. It never publishes, merges, closes PRs, reruns checks
or cancels work. `--snapshot <rest-pulls.json>` is an offline operator input; its
freshness/authenticity is unverified. Requery immediately before publication and
read back after it: this preflight is not an atomic reservation across workers.
One integration owner coordinates simultaneous publishers.

Dependency automation is excluded only for the authenticated GitHub Dependabot
principal: numeric user ID `49699333`, login `dependabot[bot]`, **and** type `Bot`.
These were verified from REST PR #663. GitHub's app principal is the identity even
when `performed_via_github_app` is null. A title, branch, label, bot-looking login,
human publisher, or unverified app name is insufficient. No other bot is excluded
without a separately reviewed trusted identity change. Unknown/missing actors
count as development; malformed snapshot identity/state blocks publication.

Authorship and category are independent of the GitHub publisher and draft state.
Both default to `unknown`, which counts. Never infer AI authorship from a human
publisher or human authorship from GitHub `User`. Categories are `feature`,
`docs-maintenance`, `security`, `acceptance`, `integration`, or `unknown`; all count.
Use an operator-reviewed metadata file keyed by PR number:

```json
{"662":{"head_sha":"<full current head SHA>","reviewed_by":"<reviewer>","review_reference":"<durable review reference>","authorship":"AI","category":"security","work_id":"<owned issue/slice>"}}
```

The reviewer must verify the authorship evidence (such as commit provenance) and
scope. The tool checks the exact head, reviewer/reference presence and allowed
values. It cannot authenticate a claim inside an arbitrary JSON file: review the
file through the normal ownership/review process; PR-authored bodies/labels are
not trusted reviewed metadata. Stale, missing or malformed metadata becomes
unknown. Do not edit historical queue items merely to classify live PRs.

Candidate evidence has `head_sha` (full SHA), `head_repo` (GitHub source repository
`owner/name`, from trusted API metadata), `head_ref`, `work_id`, `owner`, positive
integer `commit_count` and `changed_files`, `meaningful_change: true`, a nonempty
`local_validation` list of executed command/results, and `nonduplicate_review`
describing the live scope comparison. The tool rejects identical open head SHA,
source-repository-qualified branch or reviewed work ID; repository names compare
case-insensitively while refs remain case-sensitive. Same short refs in distinct
forks are independent. A missing/deleted source repository for a matching ref blocks
preflight with an explicit unknown-source error rather than claiming duplication.
Semantic duplication still requires human/owner review.
These are reviewable attestations, not proof of executed tests or meaningfulness.
Verify the actual diff/commits and preserve safe rollback before publication.

The report includes counted backlog numbers, development drafts, authorship and
category totals, and known/unknown conflict state. REST list responses often omit
`mergeable`; unknown is never clear. CI is explicitly `NOT_QUERIED`: inspect exact
head checks separately (`gh pr checks <number>` / `gh pr view <number> --json
headRefOid,statusCheckRollup,mergeable`). Never treat missing, queued, stale or
skipped checks as PASS. A report without a candidate is inventory only;
`publication_checked` distinguishes it from publication preflight.

## Live merge gate: CI / required and merge queue

The repository ruleset was switched on 2026-12-18. This section describes the live state.

- **Required check:** exactly **CI / required**. It passes only when the Python, Web and
  Repository jobs succeed and the sibling hosted gates for the exact head, **Integration /
  PostgreSQL and Redis**, **Disposable Compose / mock end-to-end**, **Dependencies /
  introduced vulnerabilities** and **Security / secret scan**, each succeeded or were
  legitimately skipped. Integration shards and Compose skip only for documentation-only
  changes through a job-level `if` (never a workflow-level `paths:` filter), and their
  aggregate jobs still report so a required check never stays pending. A failed, cancelled
  or missing gate fails the aggregate.
- **Merge queue:** the active `MJobs verified pull-request integration` ruleset enables
  the `ALLGREEN` merge queue. It requires **CI / required**, allows up to five entries
  to build and merge, and starts a group after one entry or a one-minute wait. Queue
  groups run the same sibling gates on their exact merge-group head. Do not bypass the
  queue; resolve reported conflicts through the normal PR workflow and rerun checks on
  the changed exact head.
- **Auto-merge eligibility:** a PR is eligible for native auto-merge after an independent
  non-author review GO on the exact head (DeepSeek Flash High; the reviewer stays
  comment-only and never itself merges or labels) and no unresolved review threads. The
  integration owner enables auto-merge (`agent:automerge`) after confirming both.
- **Local status retired:** **MJobs / local change validation** is no longer the required
  gate. Do not post it for new PRs. Affected local checks are still run before pushing
  and reported as evidence in the PR.
- **Unchanged safeguards:** ordinary PR process, resolved threads, no force-push, deletion
  protection, no-bypass rules, privacy, no real application submissions, independent
  review and truthful evidence. Workflow and documentation changes never edit rulesets,
  repository settings or secrets.

## Local evidence before publishing

Before pushing and again for the exact head under review, capture the full tested HEAD
and the protected base SHA validated against (fetch the base with ordinary read access,
`git rev-parse origin/main`, and verify the PR's declared base/ref). Record commit
provenance (`python -m tools.verification.commit_provenance --commit HEAD`), the changed
paths, applicable focused tests, affected integration/browser tests, and local equivalents
of previous checks. Select tests from the actual diff and user flows; database, Redis and
browser cases are needed when those paths are affected.

```bash
git fetch origin main
git rev-parse HEAD
git rev-parse origin/main   # record as the base validated against
git diff --check origin/main...HEAD
git diff --name-status origin/main...HEAD
python -m tools.verification.commit_provenance --commit HEAD
python -m pytest -q <affected-test-files>
```

```powershell
git fetch origin main
$head = git rev-parse HEAD
$base = git rev-parse origin/main   # record as the base validated against
git diff --check origin/main...HEAD
git diff --name-status origin/main...HEAD
python -m tools.verification.commit_provenance --commit HEAD
python -m pytest -q <affected-test-files>
```

Run applicable local equivalents of catalogue/progress validation, unit tests, frontend
build, and integration/browser checks when the change affects those contracts. Root
`AGENTS.md` commands are starting points, not a blanket requirement to run every expensive
suite. If browser or Docker checks are unavailable or prohibited, report `NOT_RUN` and why.
When a check fails, compare exact base and candidate to identify a pre-existing failure;
record both results, never suppress the test, and do not count a baseline failure as a
candidate pass. An independent non-author reviewer must inspect the exact diff, tested SHA,
commands/results, baseline comparison, limitations, provenance and rollback. Never expose a
write token to PR code, tests or actions. If the authorized ruleset owner changes required
rules, reconcile this policy with the live rules before proceeding; treat any unavailable
required status as a blocker, and never bypass a required status.

## Retired: MJobs / local change validation (historical)

Until 2026-12-18 the required custom commit status was exactly **MJobs / local change
validation**, posted by the authorized operator after verifying the exact head. It is no
longer required and must not be posted for new PRs. It was never a hosted check, an
independent review, integration approval or production/submission authorization.

## Consumers and verification

`tools.verification.catalogue` now validates the policy shape as well as historical
coverage/dependencies. `tools.verification.pr_queue` consumes live capacity and
candidate gates. `tools.coordination.lane_coordination` copies legacy queue files;
it does not enforce capacity. Agent skill manifest/validator and work-history
classification reference the path, not its numerical cap. Historical plans and
evidence remain historical. No old runtime capacity consumer was found beyond
the policy JSON; workers must use this preflight instead of raw PR counts or title
queries. Local policy/skill validators check documentation and command references;
execute application tests separately and report exact outcomes. Live admission
stays with the authorized owner, not PR-controlled automation.

```powershell
python -m pytest -q tests/unit/test_pr_queue.py tests/unit/test_catalogue.py tests/unit/test_agent_skills.py
python -m tools.verification.catalogue
python -m tools.verification.agent_skills
git diff --check
```


## Heavy PR validation after independent audit GO

The coordinator reserves labels named `audit-go:<40-character lowercase head SHA>`.
Apply one only after checking an independent non-author DeepSeek Flash High GO
for that exact current head, including limitations and unresolved review threads.
The label attests that decision; it is not itself a review, approval, or merge
permission. PR comments, generic `audit-go` labels, and labels for older heads do
not enable heavy jobs. Repository collaborators can technically manage labels:
this is a coordinator-controlled attestation convention, not a new authentication
boundary or an independently authenticated reviewer identity.

After the hosted budget admits the run, create the exact-head label if absent
and apply it to the PR using the coordinator's ordinary authenticated GitHub
client. An Actions job token applying a label does not reliably generate another
workflow event; do not use that path. `labeled` runs CI, integration and Compose
without another push. `unlabeled` recomputes the gate when GO is withdrawn. Remove
the matching label on a superseding HOLD. Pushes invalidate older labels by SHA
comparison; only synchronize cancels running validation. Avoid unrelated label
churn during validation, since GitHub concurrency retains only one pending run.

| Context | Python/Web, eight integration shards, Compose | Required result |
| --- | --- | --- |
| PR without exact-head GO | Deferred; hosted policy/scope/security checks remain | Blocked promptly, never a passing skipped-heavy aggregate |
| PR with GO, code changed | Run hosted, including drafts | Pass only after executed gates succeed; drafts still need ready-only siblings |
| PR with GO, documentation only | Existing docs-only skip | Existing aggregate checks still apply |
| Merge group, including documentation only | Always full hosted | All heavy and required checks must succeed |
| Main push, schedule | Existing full hosted behavior | Existing checks apply |
| Manual dispatch | Explicit current PR/base/head/GO required; full hosted only after admission | Missing or stale identity fails closed |

`CI / required`, `Integration / PostgreSQL and Redis`, and
`Disposable Compose / mock end-to-end` retain their exact names. No protection,
secret, write-token, or `pull_request_target` change is needed. Forks remain
hosted even if a collaborator supplies GO. The label must NEVER authorize local
runner access: the separate #1906 routing work must retain same-repository,
non-fork checks and pool qualification, and merge groups must remain hosted.
This change does not enable that pool or alter its container/proxy controls.


Enforcement is evaluated in workflow expressions against event labels and the
full PR head SHA, never a PR script's claimed audit output. Scope jobs check out
the candidate into `candidate` only as Git diff data, and the event's pinned base
SHA into sibling `trusted-policy`. `python -I` executes that base script over the
candidate diff without importing candidate Python or honoring its PYTHONPATH.
CI aggregate imports, sibling-check polling, and integration evidence verification
execute from the base checkout. Integration aggregates additionally check out
candidate test filenames/timing data, which the trusted reconciler reads without
importing candidate Python. Hosted skip policy must match the trusted base exactly;
changes to that policy need separate trusted-policy qualification. Candidate split
algorithm changes can fail parity against base enforcement and need a separately
reviewed compatibility plan; no candidate enforcement fallback is permitted.
Merge-group heavy scope is forced true in the workflow, including when an older
base policy would have exempted documentation. This relies on protected base
history and review of workflow changes; it does not make PR-modified workflow
YAML itself a trusted security boundary or grant labels local-runner authority.

Before composing with #1906, rebase/reconcile its routing changes under the
integration owner: retain these pinned enforcement checkouts, exact-head label
expressions, and required names; scope/policy/aggregate stay hosted; only eligible
same-repository non-fork PR heavy jobs may use the qualified local pool after GO.
Forks and merge groups must remain hosted. Neither conflicting routing variant
may merge before the combined exact head is reviewed and tested.

Label removal triggers an aggregate rejection but does not cancel an in-flight
run. A prior result can remain visible until the withdrawal run completes. The
coordinator must turn off auto-merge when recording HOLD and withdrawing GO;
do not rely on label removal alone as instantaneous revocation. No automated
unarming, label mutation, or new write permission is introduced here.


### Dispatch admission and B3 activation hold

Manual dispatch is no longer an implicit GO. The three workflows require
`trusted_base_sha`, `audit_go_head_sha`, and `pr_number`. A read-only preflight
executes `dispatch_admission.py` from protected `main` in `dispatch-bootstrap`
with Python isolated mode. It reads the authoritative PR API and requires an
open same-repository non-fork PR, base branch main, exact current base SHA,
exact head equal to the workflow dispatch SHA, and the exact-head audit label.
Only validated outputs select `trusted-policy` at the original PR base SHA.
`main` supplies bootstrap code only; it is not substituted as the policy base.
The bootstrap must first exist on protected main; until then dispatch fails
closed. No new secret or write permission is used (scope gets pull-requests read).

This admits hosted manual validation of that PR head. It does not authorize
B3 cancellation or replay of an earlier merge source. B3 must separately bind
original run/workflow/source/merge identities and the same base/GO inputs before
any cancellation, then revalidate them in its composed dispatch path. Current
local routing/fallback must stay disabled until that composition is reviewed.
See [CI composition contract](maintainers/CI_COMPOSITION.md) for the whole-run
safe-refusal constraint, required negative controls and activation conditions.
