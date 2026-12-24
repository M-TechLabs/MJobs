# B3 local PR checks - audit correction; fresh head review pending

## Complete composed gate PASS, 2026-12-22 00:03Z

The approved full B2 gate passed on clean composed source
`c1c578314557abcf5de2472a0f168e400ab959f2`, with diff base
`29e8a58a783dc5b4e533739e0b588a4b204bbc5b`, from 2026-12-21 23:43:08Z
to 2026-12-22 00:03:06Z. This supersedes the initial composition's full-gate
NOT_RUN state below; the older B3 receipts do not certify this composition.

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -u tools/dev/prepush.py --base 29e8a58a783dc5b4e533739e0b588a4b204bbc5b --integration --budget-seconds 3600 --python-timeout-seconds 3600
```

- **PASS** overall, 1197.2s; diff 0.1s, policy 0.5s, secret scan 6.2s
  (4,916 working-tree files and 1,501 branch-diff lines).
- **PASS** full unit phase, 1181.0s: JUnit 21,849 entries including subtests,
  zero failures/errors, 69 skipped entries including two expected failures;
  XML duration 1176.646s. Only a JUnit output option was added, with no filtering.
- **PASS** bounded PostgreSQL 17 / Redis 7 integration, four targets:
  16 passed and 18 subtests passed in 4.09s; phase 9.4s.
- **SKIP** web: no changed web files.
- Fixture `mjobs-prepush-c782f7de2a99` disposed; exact project-label queries
  confirmed zero containers and networks at 00:03:19Z. Slot-2 was released.

Admission used the coordinator's two-slot policy: CPU 66.0%, free RAM 22.4972GB,
slot-2 owned by B3; #75 subsequently used slot-1. Of 22 process samples from
23:43:42Z to 00:02:25Z, 12 included outside-slot processes. Identified commands
were focused source-adapter cancellation/socket-budget integration tests; two
transient processes exited before their commands could be inspected. No third
full gate was identified, but these samples do not prove isolation or absence
of load effects. The complete gate passed without a retry.

The receipt-only follow-up changes this handoff alone; executable and test
source remains exactly `c1c578314`. Its full suite includes the item6/base
#1896/#1895 changes missing from older B3 receipts. The corrected origin/main
readback on 2026-12-22 is `18089cf5defcfce72183eac507e7a886337784bb`, including
#1859 (`feb47545a`) and #1899 (dedicated JIT runner image). Both are unrelated
to the 14-file composition, with zero path overlap. #1899 changed 31 files,
including `tests/unit/test_jit_runner_image.py`; its added/changed tests are
outside the local `c1c578314` full-gate receipt. #1899 had already merged before
that gate and the prior report, so the earlier `feb47545a` annotation was stale.
`git merge-tree --write-tree 18089cf5d ffce432ce` completed cleanly with tree
`cfdd1628c4bdc4ee83df7e34410c304b7813d20c`. This is conflict evidence, not test
coverage. Fresh combined-live-base hosted checks after normal PR publication
remain required before integration.
Fresh independent review must bind the final documentation head. Remote PR
#1906 remains draft at `ff1ea18c3`, with its body untouched and auto-merge off;
publication remains coordinator/budget-gated. Local routing/fallback stay
disabled and unqualified; live measurements remain NOT_MEASURED. The workflow
definition trust prerequisite remains an activation HOLD. No new heavy gate
is needed for this documentation-only receipt.

## Local item6 composition, 2026-12-21

Branch `MulattoTech/b3-item6-composition` preserves B3 `4aa4c7f9f` and merges
approved item6 `29e8a58a783dc5b4e533739e0b588a4b204bbc5b` without changing either
parent branch or any remote. Only CI python/web and integration shard have the
local predicate, requiring exact-head GO, both enable flags and explicit pool
qualification. All enforcement/light/required jobs stay hosted with item6's
trusted base policy; all merge groups are full-heavy hosted. Candidate checkouts
are explicitly bound to the run/source SHA. Forced dispatch retains the original
source and additionally binds authoritative PR number/base/head/GO, before and
after cancellation and again in protected-main preflight.

The mixed hosted/light and queued-local-heavy regression uses both composed
workflow inventories and proves refusal without API writes. No whole-run guard
was relaxed, so fallback remains nonoperational for these mixed runs. All local
enable/qualification variables remain unset; activation is held. The platform
workflow-definition trust prerequisite in CI_COMPOSITION.md remains unresolved
until separately qualified; pinned scripts alone do not establish that boundary.

Combined focused validation: 200 tests and 76 subtests pass; policy, catalogue,
progress/dashboard, Actionlint (ShellCheck disabled), scoped Ruff including the
whole checker, diff and secret scan pass. These are new composition checks,
not a reuse of the historical full B2 receipts below. At this initial checkpoint,
full composed PG/Redis was NOT_RUN; the subsequent receipt above supersedes it.
Live runner measurements and hosted combined-base checks remain NOT_MEASURED
and NOT_RUN respectively. Fresh exact-head independent
review remains required. Corrected live-main readback `18089cf5d` includes both
#1859 and #1899 outside this item6/bf2ed4f93-based composition; #1899 tests are
not covered by the local receipt. See the corrected base-gap evidence above
and CI_COMPOSITION.md for the seven-job pre-GO estimate, which excludes other
sibling workflows.

## Complete correction gate PASS, 2026-12-21 23:01Z

The coordinator subsequently required one complete B2 gate on the executable
correction. It passed on clean source
`ff84393fe91d22edcafad33f8f1ef0c0ef88ed14`, pinned base
`4dd0cdd7baa26e828a8ba89057ab80b5f2df2235`, from 22:43:29Z to 23:01:20Z:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -u tools/dev/prepush.py --base 4dd0cdd7baa26e828a8ba89057ab80b5f2df2235 --integration --budget-seconds 3600 --python-timeout-seconds 3600
```

- **PASS** overall in **1070.4s**; diff 0.1s, repository policy 0.4s and secret
  scan 6.2s (4,905 files, 1,327 branch-diff lines).
- **PASS** full unit phase, 1054.4s: JUnit 21,782 entries including subtests,
  zero failures/errors, 67 skipped and two expected failures; XML duration
  1050.228s. Only a JUnit output option was added; no filtering or weakening.
- **PASS** bounded PostgreSQL 17 / Redis 7 integration, four targets:
  **16 passed and 18 subtests passed in 4.36s**; phase 9.4s.
- **SKIP** web: no changed web files.
- Fixture `mjobs-prepush-9b0b0d4cc820` disposed; exact ownership-label queries
  confirmed zero containers/networks at 23:01:37Z. The B3 exclusive lock was then
  released. All 22 process samples, 22:43:59Z-23:01:18Z, found no foreign heavy
  suite; this is sampled evidence, not continuous host attestation.

This subsequent receipt supersedes the initial correction's NOT_RUN full-gate
state below. Its evidence-only follow-up commit changes this handoff alone;
executable/test source remains exactly `ff84393fe`. The newer PR-base tests from
#1896/#1895 remain outside this pinned-base local receipt, so fresh combined-base
hosted checks and independent exact-head DeepSeek review remain required.
Auto-merge stays off and live runner measurements remain NOT_MEASURED.

## Audit correction, 2026-12-21 22:40Z

Independent review of published PR #1906 head
`ff1ea18c33324062391f7a7967e3c0264df2b0c6` found a blocking trust-boundary gap:
maintainers can enqueue fork PRs into merge groups, whose event payload does not
establish constituent PR origin. The old queue-branch name check was not proof
of same-repository/non-fork source. This section supersedes historical claims
below that merge groups qualify for local routing or fallback.

Correction: every job in CI and integration routes `merge_group` to hosted
runners regardless of enable variables. The controller rejects non-PR events
before job lookup or mutation, and its direct target resolver also rejects queue
sources. Same-repository PR fallback still uses authoritative `/pulls/{number}`
repository/fork validation; cancellation confirmation, duplicate/no-retry guards,
required names, PR/ref concurrency and ready_for_review behavior are unchanged.
No settings, variables, secrets, pool files or existing merge-queue tests changed.

Regression-first proof: eight new cases failed on the old source (six controller
cases, two workflow cases). After correction the four focused suites passed
**137 tests and 76 subtests**; the final focused run took 2.48s. Added policy
mutations cover queue/fork/repository bypasses
in each workflow. Repository policy, catalogue, progress validation, dashboard,
Ruff, secret scan and Actionlint (ShellCheck disabled) pass. Current correction validation is
scoped: the full B2/PG/Redis receipt below belongs to source `760c5bdb`, not this
new executable change. No additional full suite or Docker fixture was launched.

Publication base readback is `bf2ed4f93ef5b040f08a577190c4454e486a2c62` versus
the locally full-gated pinned base `4dd0cdd7baa26e828a8ba89057ab80b5f2df2235`.
Independent review reports that merges #1896/#1895 touch 11 unrelated files with
no B3 overlap; their added/changed unit tests were **not in the local full-gate
receipt**. No rebase is required under the coordinator's instruction. Fresh
exact-head hosted checks on the combined base are required before merge (or a
coordinator-required rerun if hosted evidence is insufficient).

Keep auto-merge off and variables unset; publish only after fresh A1 admission,
then obtain a fresh exact-head independent DeepSeek review. All real runner,
fallback and teardown measurements remain NOT_MEASURED. The corrected live plan
in README verifies that every merge group, including enqueued fork PRs, stays
hosted and receives no controller cancellation/dispatch.

## Final exclusive gate, 2026-12-21 21:24Z

The complete approved B2 gate **PASS** used clean source
`760c5bdb71c9ae7d79f51d1b79e1ccdb4de1c33b`, pinned main base
`4dd0cdd7baa26e828a8ba89057ab80b5f2df2235`, Windows and the existing pinned
Python 3.12.10 environment. This evidence update changes documentation only;
it does not claim that the full suite executed on the subsequent documentation
commit. The command began at 21:24:32Z and completed in **1083.8 seconds**:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -u tools/dev/prepush.py --base 4dd0cdd7baa26e828a8ba89057ab80b5f2df2235 --integration --budget-seconds 3600 --python-timeout-seconds 3600
```

- **PASS** diff-check (0.1s), repository-policy (0.4s), secret-scan (6.6s;
  4,905 working-tree files and 1,184 branch-diff lines).
- **PASS** full `tests/unit` phase (1064.7s). The retained JUnit report records
  21,769 entries including subtests, zero failures/errors, 67 skipped and two
  expected failures; XML suite duration 1060.611s. The only additional pytest
  option requested a JUnit output file; no tests were filtered or weakened.
- **PASS** bounded PostgreSQL 17 / Redis 7 Docker integration (12.0s), four
  targets: **16 passed and 18 subtests passed in 6.82s**.
- **SKIP** web: no changed web files; this is not a frontend validation claim.
- Fixture `mjobs-prepush-f4be79e31d2b` was disposed; exact ownership-label queries
  verified zero containers and zero networks remaining at 21:44Z. No broad cleanup
  was performed. The coordinator's B3 exclusive lock was released after completion.
- All 23 host process observations between 21:25:05Z and 21:42:14Z recorded no
  foreign heavy suite. This is sampled evidence, not continuous host attestation.

The preceding complete attempt on this same head failed the unchanged
`test_source_http_admission_bounds_004.py::test_next_request_recovers_without_bypassing_reserved_spacing[False-get_json]`
with `SOURCE_TIME_LIMIT` at line 99; PG/Redis did not run. Focused fresh-process
diagnosis then passed 10/10 on B3 and 10/10 on pinned clean main, in 0.924-1.206s.
The HTTP client blob `a17d91312ea95c2f055f09aabb822337ecfd8b11` and test blob
`1d66ad28a5cd022a4947a401351f24919ce6505c` were identical on both heads.
Concurrent suites were subsequently observed and interrupted attempts were not
counted as passes. No source/test fix or weakening was applied: load/order
sensitivity remains plausible but unproven. The coordinator authorized this one
final run after enforcing the exclusive slot; it passed both complete phases.

Raw gate, JUnit, process-observation and diagnosis receipts remain local in the
worker's temporary evidence directory. Publication requires a fresh open A1 gate;
independent exact-head DeepSeek review and hosted checks remain pending. Auto-merge
is off. Local pickup, hosted fallback, cancellation-race and ephemeral-runner
teardown measurements are **NOT_MEASURED**; use the qualification plan in README.
Routing remains opt-in and repository variables/settings were not changed.

Earlier sections below are historical receipts, superseded by the complete PASS
above for the tested source; they do not establish live runner qualification.

## Baseline classification and main reconciliation, 2026-12-21 20:51Z

The corrected full gate on clean `7e8babb817739ac696488038eeda3c73a48c5c51`
completed with **1 failed, 11430 passed, 67 skipped, 2 xfailed, 11 warnings and
10269 subtests passed** in 1339.00s; overall prepush 1355.0s. The only failure was
`test_llm_shared_admission.py::SharedAdmissionTests::test_explicit_default_engines_share_file_database_concurrency_and_rate`
at line 244: `the shared provider rate token must block dispatch`. Both earlier
concurrency-contract failures were resolved. PG/Redis was NOT_RUN after the unit
failure. B2's final receipt named moving `origin/main` as `4dd0cdd7baa2`, while the
immutable tested B3 head still branched from `06d857452`; those facts are distinct.

Coordinator message `msg_0dd3c7b9649f` authorized repeated focused diagnosis on B3
and clean pinned main, then reconciliation and ONE complete gate. The exact test
was run as ten fresh pinned-Python pytest processes per head, two heads in parallel:
**B3 10/10 PASS**, **clean main 4dd0cdd7b 10/10 PASS**. Per-process durations were
1.073–1.613s at 20:50:22–20:50:35Z. No tests, clocks, waits, rate settings or source
were modified. The test itself clears the environment and sets a 30-second window.
The baseline checkout is retained at
`H:\DEV\MJobs-worktrees\b3-main-diagnosis-4dd0cdd7b` with detached exact main HEAD.
Raw logs, UTC/elapsed records and non-secret environment metadata are local only.

Shared-admission code and test blobs are identical on the two heads:

- `services/ai/shared_admission_store.py`: `c0fc6ec859659359593b40e8328d32a308a5ac85`.
- `services/ai/telemetry.py`: `67d393cff787f721f7aeee826b3efc8af22c250b`.
- `tests/unit/test_llm_shared_admission.py`: `9efb01f85fc2c00f3424a952027d9c7611f9d764`.

Classification: **not reproduced in focused runs; no deterministic B3 regression
shown**. Fixed database-wall-clock windows use `floor(now / window_seconds)` and
the test does not freeze that clock, so a boundary/timing failure is plausible;
it is NOT a proven root cause or proof the complete suite passes. No baseline
failure was observed in these twenty focused runs. Do not weaken or skip the test.

Merged pinned protected main `4dd0cdd7baa26e828a8ba89057ab80b5f2df2235` into B3
with merge commit `e518464c2b0b0356804acffbf728c145d838bd5f`, preserving prior B3
commits. There were no conflicts or B1 policy overlaps. Focused CI/B3/merge-queue
checks on the merged source: **124 passed, 76 subtests passed** in 3.07s.
The next full gate pins `--base 4dd0cdd7baa26e828a8ba89057ab80b5f2df2235` to avoid
moving shared-ref evidence, with `--integration --budget-seconds 3600
--python-timeout-seconds 3600`. Publication still requires a complete green gate,
A1 open, and fresh independent review; all live measurements remain NOT_MEASURED.

## Concurrency correction authorized 2026-12-21 20:24Z

Coordinator messages `msg_dc9dfd7cb85d` and `msg_970f46358326` authorize fixing
and retesting the demonstrated concurrency regression, without weakening tests.
The preceding 3600-second run on clean `ed07b2cb953096f9f4af651a1bb553849a7f6671`
completed with **2 failed, 11429 passed, 67 skipped, 2 xfailed, 11 warnings and
10269 subtests passed**, in 1380.37s (overall gate 1393.5s). Failures were the
existing `test_merge_queue_gates.py` assertions at lines 208 and 245: B3 had
replaced the existing CI PR/ref groups with a SHA-only group. PG/Redis did not run.

Correction preserves the original CI `fast-pr-{number}` / `fast-{ref}` groups and
its unchanged ready_for_review cancellation exception. Integration likewise keeps
its original PR/ref group and PR cancellation semantics. Only forced
workflow_dispatch uses separate `fast-fallback-{sha}` / `integration-fallback-{sha}`
groups. No existing tests were edited. The original cancellation/readback barrier
remains the cross-group no-overlap control.

Focused result on corrected source: **PASS**, 124 tests and 76 subtests in 3.30s:
`python -m pytest -q tests/unit/test_merge_queue_gates.py tests/unit/test_local_pr_fallback.py tests/unit/test_public_ci_tools.py tests/unit/test_final_ci_integrity.py`.
Actionlint (ShellCheck disabled) and whitespace validation also passed. Next run:
`python tools/dev/prepush.py --integration --budget-seconds 3600 --python-timeout-seconds 3600`.
Publication remains gated on that complete result, fresh A1 and independent review;
no live measurement is claimed. Earlier sections below are historical receipts.

## Latest resume: task_4637a035db07, 2026-12-21 19:57Z

This section supersedes the prior dispatch publication hold below. Approved B2
PR #1898 is merged. B3 rebased cleanly onto main
`06d85745231007e36db9ad919a894a7090ffc37e`; exact tested source commit is
`12264dbc3bea752c1b90f00581e8705250503e7d`. Branch/worktree are unchanged.
B1 pool PR #1901 is published at `e4706706d905470224cb9afb49f6d7d068915c0f`;
its eight pool files do not overlap B3 policy or workflows, so there is no current
B1 policy conflict and the publication-order prerequisite is satisfied.

Executed with the pinned interpreter on a clean tree, 19:41:56–19:56:56Z:

`H:\DEV\MJobs\.venv\Scripts\python.exe -u tools/dev/prepush.py --integration`

- **PASS** diff-check (0.1s), repository-policy (0.6s), secret-scan (10.6s;
  4,894 files and 1,065 branch-diff lines).
- **FAIL** `python -m pytest -q tests/unit`: timeout after 888.7s, exhausting
  the approved command's default 900-second fast budget.
- **NOT_RUN** PostgreSQL 17 + Redis 7 Docker integration: the approved command
  stops on the failed fast phase. This is not equivalent to a B2 integration PASS.
- Clean-source receipt: `Revision: 12264dbc3bea (clean)`;
  `Base: origin/main (06d857452310)`; `Runtime: 900.0s / 900s budget`.

Follow-up diagnosis: **PASS**, 11,498 tests collected in 6.32s with
`python -m pytest --collect-only -q tests/unit`; collection is not the slow phase.
The owned unit process remained CPU-active during the run and was absent after
its timeout. The approved prepush runner discards partial captured pytest output
on TimeoutExpired, so no failing or active test identity can be claimed from this
receipt. Do not label this an observed product regression or a passing full suite.
No blind repeat of the same timed-out gate was launched.

Exact-source focused rerun: **PASS**, 107 tests + 76 subtests in 3.08s using the
three B3 test modules listed below. Ruff, actionlint (ShellCheck disabled),
commit provenance and patch whitespace checks also passed after rebase.

Live read-only reconciliation: `CI / required` remains the sole required context,
merge queue ALLGREEN is enabled, and no rules/settings were changed. A1 snapshot
at 19:45:53Z was hosted running=11, queued=0; local running=0, queued=0. It is
historical and must be refreshed immediately before eventual publication.

**No push, PR, independent audit, auto-merge, activation or live measurement.**
The B3 source remains unpublished; pickup/fallback/teardown timings remain
**NOT_MEASURED**. Coordinator escalation `msg_3eaa833a3b6f` reports the exact gate
failure. Next action is resolving the broad-unit runtime blocker (a diagnosed,
bounded larger timeout or baseline test investigation), then obtaining a complete
approved B2 fast + PG/Redis receipt, refreshing A1, publishing B3, and requesting
fresh exact-head DeepSeek review with auto-merge off. This checkpoint-only update
changes no executable or verification inputs; tests above bind the named source
commit and unchanged source bytes, not a newly executed whole-suite PASS.

## Prior dispatch checkpoint (historical)

Worker task `task_af2814e6f0ee`, December 21, 2026. Worktree
`H:\DEV\MJobs-worktrees\b3-local-pr-checks`, branch
`MulattoTech/b3-local-pr-checks`, base `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`.
Only B3-owned workflows, controller, tests and narrow policy validation changed.
B1's `infra/local-runner/pool/` and existing reviewed workflow hashes are untouched.
Integration must reconcile B1's independent edits to `tools/ci/check_repository.py`.

Implemented: opt-in same-repository non-fork PR / merge-group local routing;
hosted fork and disabled routes; stable check names; original merge-source capture;
branch/source SHA guard before checkout; serialized watchdog; exact API mapping,
unstarted-job, cancellation-confirmation, workflow-blob and duplicate checks;
observe and disable controls. `README.md` contains the API contract, guard matrix,
platform limits and live qualification plan. Nothing was enabled or deployed.

## Executed local verification

Pinned interpreter: `H:\DEV\MJobs\.venv\Scripts\python.exe`, Windows, no installs.
Final focused validation on the committed source bytes, 2026-12-21 around 18:57Z:

- `python -m pytest -q tests/unit/test_local_pr_fallback.py tests/unit/test_public_ci_tools.py tests/unit/test_final_ci_integrity.py`: **PASS**, 107 tests and 76 subtests.
- `python -m tools.ci.check_repository`: **PASS**, zero errors.
- `python -m ruff check tools/local_runner/pr_fallback_watch.py tests/unit/test_local_pr_fallback.py`: **PASS**.
- `actionlint -shellcheck= .github/workflows/ci.yml .github/workflows/integration.yml .github/workflows/local-pr-fallback-watch.yml`: **PASS**. ShellCheck was disabled; no ShellCheck claim.
- `git diff --check`: **PASS**.

Broader attempt, 18:52–18:56Z:
`python -m tools.dev.prepush --base e39331a --budget-seconds 240`: **FAIL**.
Diff/policy/secret scan passed (4,891 files); full `pytest -q tests/unit` timed out
after 230.3 seconds within the 240-second command budget. B3 review edits continued
during that broader run; it is diagnostic output, not final-source acceptance.
No final full-unit PASS is claimed, and this run does not satisfy B2 integration.

## Publication and resume gate

Coordinator message `msg_60de05201a6d` explicitly holds push/PR until B2 is approved.
B2 PR #1898's published candidate was reported as
`f1a915c5a1f2007f247017556ac2ff1e0d144d17`, but review/checks remained pending and
its owner's worktree had newer edits. B3 did not run that worktree's integration
implementation, copy its code, or treat it as approved. PG17+Redis7 integration:
**NOT_RUN / HELD**, not replaced by PostgreSQL-only tests.

No push, PR, hosted validation, DeepSeek audit, auto-merge arming, merge, runner
provisioning or live fallback measurement occurred. Live timing and ephemeral
teardown: **NOT_MEASURED**. No settings/secrets/rulesets/permissions/billing changes.
The local check source has a self-review only, not independent approval.

After B2 merges or the coordinator supplies an approved stable command/revision:
reconcile and rebase current main, resolve the narrow policy overlap, run approved
`python tools/dev/prepush.py --integration`, capture exact-head fast + PG/Redis
evidence, rerun affected focused checks, and inspect A1 hosted counts before
publication (hold if running >=18 or queued >15; count local jobs separately).
Then push normally, open a PR with this evidence and the README contract, request
fresh exact-head independent DeepSeek review, and keep auto-merge off. Do not
claim measured fallback behavior or enable routing before B1/live qualification.
Stop new admissions at 2026-12-22T03:45Z and all work at 04:00Z unless newly directed.

Rollback before publication is removal of this isolated commit by normal review;
preserve branch/worktree and old refs. Runtime rollback is to disable either local
enable variable for future runs; in-flight/cancelled runs need explicit inspection.
