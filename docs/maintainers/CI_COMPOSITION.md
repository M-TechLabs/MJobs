# Local composition update

B3 branch `MulattoTech/b3-item6-composition` merges approved item6 `29e8a58a783dc5b4e533739e0b588a4b204bbc5b` into preserved B3 `4aa4c7f9f34d1a1b16b3aff0e74dc4a027d648ca`, without changing either parent branch or remote. The following item6 notes are historical input contracts; the mixed-run refusal regression now runs against both combined workflow inventories. After merging current main, job runner selection follows main's owner-decided heartbeat routing (CI `python`/`web`/`repository` and integration `shard` via `needs.changes.outputs.local`; forks and merge groups stay hosted), while B3's trusted-policy enforcement, exact-head audit gating, dispatch admission and fail-closed fallback controller are preserved. The fallback still refuses mixed runs and remains disabled. Dispatch is additionally bound to original merge source and authoritative base/head/PR/GO.

Live main `feb47545a6e63b059370cc3f32f7d7edde6072f9` includes unrelated #1859 changes not present in this composition, whose item6 base is bf2ed4f93. The earlier #1896/#1895 base delta is now included by the local merge but historical full B2 receipts predate it. Current validation is focused/static only, not a full composed PG/Redis or combined-live-base hosted receipt. Fresh full validation requires a granted local slot; fresh exact-head independent review and hosted combined-base checks remain mandatory before integration. No source or workflow-definition trust prerequisite is waived.

Pre-GO capacity estimate: three CI jobs (scope, policy, required), two integration jobs (scope, required), and two connected-acceptance jobs (scope, required): seven jobs in these workflows, excluding sibling security/dependency/environment jobs. Some aggregates fail closed awaiting GO; this is not green acceptance or a reason to reduce the dispatcher estimate without approval.

# Item6 and B3 composition contract

Item6 source is an all-hosted candidate. B3 local head
`4aa4c7f9f34d1a1b16b3aff0e74dc4a027d648ca` is a separate correction, not consumed
or integrated here. Neither historical audit nor test receipt validates a
future combined tree. Coordinator controls composition order and activation.

## Safe refusal and disabled fallback

B3 reports that `unstarted()` requires EVERY job in the run to be queued,
unassigned, unstarted and local-labeled. Item6 deliberately keeps scope,
repository/policy, required aggregates and sibling checks hosted; scope also
finishes before dependent heavy jobs queue. Consequently a mechanical composition
makes that whole-run predicate false and fallback refuses before replacement.
This is safe refusal, not working automatic fallback.

Keep local routing and fallback disabled/unset. Do not loosen `unstarted()`,
ignore hosted jobs, cancel/replay a partially executed workflow, or bypass
no-retry and identity guards to make the mixed run eligible. A future heavy-only
fallback needs a separately reviewed isolation/cancellation/identity protocol
that proves no duplicate execution. This document does not authorize that work.

The B3 owner must add a composed regression with hosted scope/policy/required
jobs and queued local heavy jobs: replacement returns Refused and performs no
API writes. Also cover completed scope, assigned/started heavy work, cancellation
races, duplicate/no-retry and changed source. Item6's tests prove its current jobs
all remain hosted and expose no force-hosted controller path; they do not claim
that B3's absent controller was executed in this checkout.

## Required composition boundaries

- Scope, policy and aggregates remain hosted. Only explicitly identified heavy
  PR jobs may be local after same-repository/non-fork checks, exact-head GO and
  pool qualification. Forks and merge groups always remain hosted.
- Merge groups run full heavy validation even for documentation-only diffs;
  replace B3's older docs-only merge-group skip with item6's full-heavy rule.
- Candidate source stays outside enforcement imports. Pinned `trusted-policy`
  base code reads candidate Git diff/test inventory as data only. Preserve
  hosted skip-policy equality and required names.
- PR GO uses exact-head label expressions, not candidate outputs or comments.
  Coordinator owns labels and unarming on HOLD. Withdrawal is not instantaneous
  cancellation of existing runs and results.
- Dispatch has no PR event payload. Item6 verifies explicit PR number/base/head
  against the live PR API and exact GO, then uses the validated original base.
  Never treat non-PR as automatic GO or use candidate `github.sha` as policy base.
  B3 must also preserve original run/source/workflow-blob identity, expected
  merge source and cancellation/no-retry barriers; hosted manual head validation
  is not permission to replay an earlier source. Missing/stale identity refuses.

## Workflow-definition trust prerequisite

Expressions and trusted scripts do not protect a workflow definition that itself
was altered in a PR. Enforcement depends on protected base history and retained
outside-contributor approval plus review of workflow YAML changes. An approved
modified workflow can still alter its jobs/expressions. Keep activation HOLD if
that platform prerequisite is unresolved; do not change settings/rulesets or
claim this patch creates a new platform security boundary. Bootstrap code comes
from protected main; original-base enforcement comes from the validated pinned
base, never the supplied candidate revision.

## Evidence and next gate

Item6 is based on `bf2ed4f93ef5b040f08a577190c4454e486a2c62`. Live origin/main was
observed at `feb47545a6e63b059370cc3f32f7d7edde6072f9`; no rebase or B3 source
consumption occurred. The coordinator reports #1859 and other unrelated base
changes and a clean merge-tree; that is not a combined runtime test.

After coordinator-approved composition, rerun affected workflow/policy/admission,
fallback and routing tests, required local validation, whole-checker Ruff,
combined-base hosted checks and fresh independent exact-head review. Preserve
old failures and scoped Ruff claims rather than extending them to new files.
B3's old full gate cannot certify newer main or composed inputs. Live local
pickup/fallback/cancellation/ephemeral teardown remains NOT_MEASURED.

No push, label, auto-merge, integration or local activation is authorized by this
document. Publication also requires dispatcher budget admission and no active
run for the PR; coordinator alone applies audit-go after verified independent GO.
