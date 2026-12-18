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
6. **GitHub Actions and merge queue.** Actions is enabled. The gating workflows
   (CI, Integration, Disposable Compose, Dependencies, Secret scan) also run on
   `merge_group`, and **CI / required** aggregates them. Until the ruleset is switched
   they remain non-blocking and the owner-operated **MJobs / local change validation**
   status stays the required check. Once hosted CI is green on `main` and the ruleset
   is switched (see the target flow below), **CI / required** plus merge queue is the
   merge gate and the local status is retired as the required gate.
7. **Independent review.** Review is by a reviewer who did not author the change.
   DeepSeek Flash High is the only approved hosted AI reviewer (an approved exception)
   and may run in parallel with an optional Codex or Claude reviewer. No other paid
   hosted review is used. Security or data-integrity changes get a second independent
   reviewer. Review automation is comment-only, as Dylan approved: it never approves,
   merges, labels, changes required checks or settings, and never receives secrets or
   write tokens from PR code. This standing rule does not depend on any workflow
   change landing. Secret-scan results are reported redacted. An automated AI review
   comment is never human review or approval, and neither is a status check.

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

## Target flow: CI / required plus merge queue

Approved 2026-12-18. Effective only after the repository ruleset is switched, which is done
by the ruleset owner after this change merges (workflow and documentation changes never edit
rulesets or repository settings).

- **Required check:** exactly **CI / required**. It passes only when the Python, Web and
  Repository jobs succeed and the sibling hosted gates for the exact head, **Integration /
  PostgreSQL and Redis**, **Disposable Compose / mock end-to-end**, **Dependencies /
  introduced vulnerabilities** and **Security / secret scan**, each succeeded or were
  legitimately skipped. Integration shards and Compose skip only for documentation-only
  changes through a job-level `if` (never a workflow-level `paths:` filter), and their
  aggregate jobs still report so a required check never stays pending. A failed, cancelled
  or missing gate fails the aggregate.
- **Interim (from 2026-12-18):** the strict up-to-date rule is off until the merge queue is enabled. Do not update a PR with `main` only to catch up; update only when GitHub reports a merge conflict, validate the current head and record the base SHA validated against.
- **Merge queue** replaces the strict up-to-date rule: the queue validates each PR on its
  merge-group commit, so authors no longer rebase just to satisfy up-to-date.
- **Auto-merge eligibility:** a PR is eligible for native auto-merge after an independent
  non-author review GO on the exact head (DeepSeek Flash High; the reviewer stays
  comment-only and never itself merges or labels) and no unresolved review threads. The
  integration owner enables auto-merge (`agent:automerge`) after confirming both.
- **Local status retired:** at the ruleset switch, **MJobs / local change validation** stops
  being the required gate. Do not post it for PRs after the switch; the section below applies
  only until then. Affected local checks are still run before pushing.
- **Unchanged safeguards:** ordinary PR process, resolved threads, no force-push, deletion
  protection, no-bypass rules, privacy, no real application submissions, independent
  review and truthful evidence.

## Local validation gate until the ruleset switch (transition only)

GitHub Actions workflows run on PRs as non-blocking checks; they do not gate merge
yet. Do not describe a hosted run as a required check or as the local status. The
required custom status context is exactly **MJobs / local change validation**. It records an authorized operator's evidence; it is not a GitHub
Actions check, independent review, integration approval, or production/submission
authorization. Preserve PR, thread-resolution, deletion and
force-push protections. Do not bypass required checks or change rulesets.

For each PR, capture the full tested HEAD and the protected base SHA it was validated
against. Fetch the base using ordinary read access, record `git rev-parse origin/main`,
and verify the PR's declared base/ref.

**Interim (strict up-to-date off until the merge queue is enabled):** the PR does not
need to include the current base. Do not update or rebase it only to catch up; update
only when GitHub reports a merge conflict or the candidate changes. Validate the current
head, record the base SHA validated against in the status description, and repeat checks
on the new exact HEAD whenever the head changes. Never reuse a result from an older head.

**After the merge queue starts:** the queue builds and tests each PR on its merge-group
commit, so the ancestor check (`git merge-base --is-ancestor origin/main HEAD`) and
rebase-on-advance steps are no longer required of authors. Resolve conflicts when reported.
Record the validated base SHA and head SHA as above and rely on the merge-group result of
**CI / required** for integration with the latest base. Record commit
provenance (`python -m tools.verification.commit_provenance --commit HEAD`), the
changed paths, applicable focused tests, affected integration/browser tests, and
local equivalents of previous checks. Select tests from the actual diff and user
flows; database, Redis, and browser cases are needed when those paths are affected.

Example shell preflight and evidence commands (run in the checked-out PR worktree):

```bash
git fetch origin main
git rev-parse HEAD
git rev-parse origin/main   # record as the base validated against
# Optional while strict up-to-date is off; not needed once the merge queue validates the merge-group commit:
git merge-base --is-ancestor origin/main HEAD
git diff --check origin/main...HEAD
git diff --name-status origin/main...HEAD
python -m tools.verification.commit_provenance --commit HEAD
python -m pytest -q <affected-test-files>
```

PowerShell equivalent:

```powershell
git fetch origin main
$head = git rev-parse HEAD
$base = git rev-parse origin/main   # record as the base validated against
# Optional while strict up-to-date is off; not needed once the merge queue validates the merge-group commit:
git merge-base --is-ancestor origin/main HEAD
git diff --check origin/main...HEAD
git diff --name-status origin/main...HEAD
python -m tools.verification.commit_provenance --commit HEAD
python -m pytest -q <affected-test-files>
```

Run applicable local equivalents of catalogue/progress validation, unit tests,
frontend build, and integration/browser checks when the change affects those
contracts. Root `AGENTS.md` commands are starting points, not a blanket requirement
to run every expensive suite. If browser or Docker checks are unavailable or
prohibited, report `NOT_RUN` and why. When a check fails, compare exact base and
candidate to identify a pre-existing failure; record both results, never suppress
the test, and do not count a baseline failure as a candidate pass. An independent
non-author reviewer must inspect the exact diff, tested SHA, commands/results,
baseline comparison, limitations, provenance, and rollback before status reporting.

Only the authorized repository owner/operator may report the custom context, and
only after verifying the current PR head, exact tested SHA, clean applicable
results, independent review, resolved review threads, and the evidence URL, and
recording the base SHA the results were validated against (the PR need not include
the current base while strict up-to-date is off; after the merge queue starts, its
merge-group run of **CI / required** covers integration with the latest base). Recheck
these facts immediately before reporting; if the head changed, results are stale and
the gate must be repeated. A base that advanced without a reported merge conflict does
not by itself make results stale. Never expose a write token to PR code, tests,
actions, or an untrusted contributor. This commit-status call is a manual operator
action; never run it from PR-controlled code:

```bash
head='<verified full tested PR head SHA>'
evidence_url='<reviewable PR evidence URL>'
gh api --method POST "repos/MulattoTech/MJobs/statuses/${head}" \
  -f state=success \
  -f context='MJobs / local change validation' \
  -f description='Base <verified full base SHA>; local results verified; review complete' \
  -f target_url="$evidence_url"
```

Report `state=failure` when an applicable check fails; do not report success for
incomplete evidence. Verify the resulting commit status context, state, target URL,
and exact SHA with a read-only API query. Never describe this commit status as a
hosted workflow/check run or use it to waive a separately required check.

Until the ruleset switch described above, the only required status is **MJobs / local change validation**. Under the interim state (strict up-to-date is off until the merge queue is enabled) a PR must
record the base SHA it was validated against, update only on a reported merge conflict, follow the ordinary PR process, have all review threads
resolved, and preserve no-bypass rules plus deletion and force-push protections.
The hosted checks **CI / required**, **Integration / PostgreSQL and Redis**,
**Disposable Compose / mock end-to-end**, **Dependencies / introduced
vulnerabilities**, and **Security / secret scan** run as non-blocking checks until the switch; after it, **CI / required**
is the one required check and aggregates the others. The ruleset owner switches only after
they pass on `main` and the live rules are reconciled with this policy. Until then, a failing non-blocking check is
still reported and must be fixed or explained before ready-for-merge. If the
authorized ruleset owner changes required rules, reconcile this policy with the
live rules before proceeding; preserve existing protections and treat any
unavailable required status as a blocker until an authorized gate is available. Never bypass a required status or treat this local
status as release or integration authorization.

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
