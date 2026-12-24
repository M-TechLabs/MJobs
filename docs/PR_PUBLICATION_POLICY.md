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
6. **GitHub Actions and the merge gate.** Actions is enabled. The `ci.yml` gating
   workflow keeps `pull_request` and `merge_group` triggers and calls Integration,
   Disposable Compose, Dependencies and Secret scan as `workflow_call` workers;
   **CI / required** evaluates their needed results fail-closed. The ruleset was switched on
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
   done by the workflow or a worker. A missing `DEEPSEEK_API_KEY` is a clean skip. The workflow uses a
   per-PR concurrency group (`deepseek-first-pass-review-<PR number>`) with
   cancellation enabled for superseded PR runs. It runs only after the coordinator
   issues the exact-head `audit-go:<full SHA>` label; labeled/unlabeled events
   reevaluate that gate. This replaces the former global serial group. It provides
   no cross-PR provider semaphore: the coordinator must bound GO issuance to the
   hosted-job budget and provider capacity, and must not issue concurrent GO labels
   beyond those limits. Each run makes one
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
   instead of reporting a misleading green check. It keeps comment-only
   permissions; independent review must establish the initial GO separately.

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

- **Required check:** exactly **CI / required**. On a PR before independent exact-head
  audit GO, this is **light readiness only**, not proof of integration or acceptance.
  Only CI-fast (including Python/unit, Web/build, Repository and its aggregate),
  secret scan and dependency review allocate runners. Existing draft/docs-only
  scoping within those light workflows remains. Heavy workflow calls are skipped
  before GO and appear as SKIPPED; they are not PASS and are not left pending
  indefinitely. After GO, integration and Compose calls enforce their original
  draft/docs-only exceptions. On **every merge_group**, including docs-only groups,
  Python, Web, integration shards, Compose, dependencies and secret scan must
  actually succeed; a missing, failed, cancelled, timed out or skipped gate fails
  the queue aggregate. The workers run inside the `ci.yml` dependency graph, so
  their check names appear as `<caller> / <called>`; **CI / required** reads the
  needed job results explicitly and never polls check runs from a runner while
  waiting. Labeled/unlabeled PR events do not rerun dependency review or secret
  scan; their light calls are deliberately skipped on those events, while the
  head's non-label run owns those scans. `CI / required` accepts such a skipped
  light call only after one read-only exact-head check-run lookup proves the new
  `<caller> / <called>` light check runs already succeeded for that exact head;
  failed, cancelled, pending, missing or unreadable prior scans fail closed.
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

## Exact-head audit GO and hosted scheduling

The integration coordinator alone issues `audit-go:<full lowercase PR head SHA>`
after a fresh independent non-author GO on that exact head. Heavy PR job conditions
use GitHub's direct expression
`contains(github.event.pull_request.labels.*.name, format('audit-go:{0}', github.event.pull_request.head.sha))`.
No PR-controlled script supplies or overrides this authorization. Generic `audit-go`,
short hashes, old-head labels, comments and label substrings do not match. A new
push invalidates the previous head's label; labeled/unlabeled events reevaluate.
GitHub expressions compare strings **case-insensitively**, so an uppercase variant
also matches. Canonical lowercase issuance is a coordinator convention, not an
engine-enforced case-sensitive check. Collaborators able to apply labels are trusted;
external fork authors cannot apply repository labels. Fork jobs remain hosted.

Workflow YAML itself is editable in a PR. Protected review of all workflow changes
and coordinator control of label issuance are prerequisites; this is not a sandbox
against a collaborator who can modify workflows or label an unaudited head. This PR
changes no rulesets, settings, secrets, runner activation or local routing. The live
ruleset currently requires CI / required and ALLGREEN merge queue; it does not itself
prove the independent audit. Do not bypass the queue or mistake pre-GO green for
full validation. See [GitHub expression semantics](https://docs.github.com/en/actions/reference/workflows-and-actions/expressions).

Before GO, **all jobs** in integration, connected acceptance, scoring acceptance,
AI task settings acceptance, Codespaces, Fleet and automatic DeepSeek first-pass
review are skipped without allocating a runner. After GO, existing PR path filters
still apply to specialized workflows. All validation families run on merge_group
without PR path/draft/docs filtering; DeepSeek remains PR-only and comment-only.
The documentation verification comment is manual-only, preventing CI-fast completion
from triggering a fourth pre-GO family. The first-pass DeepSeek run cannot establish
the initial GO; independent review must happen separately before the coordinator labels.

The `ci.yml` PR run cancels superseded work for the same PR. Called workers retain
their per-family concurrency groups, and non-PR validation groups include the unique
run ID, with cancellation disabled, so even pending merge-group runs cannot supersede
each other through a shared concurrency group.

This item68 change overlaps PR #1906's item6 trusted-gate workflow edits. The
integration owner must reconcile or supersede duplicate gating before either merges;
#1906 and its B3 runner routing are not source inputs to this change. Local routing
and activation remain unchanged. Apply fast-checks before the separate PR #1909
web-only fastlane route; this change retains the existing fast-job conditions so
the route can compose without a workflow conflict. Merge-group scope always emits
heavy=true, including documentation-only groups. PR #1909 owns its runner policy
exception and routing qualification; neither is included here. Publication requires fresh independent exact-head
review, no active branch run and running + queued + expected hosted work below 25;
auto-merge remains off and initial PR labels remain empty.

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
