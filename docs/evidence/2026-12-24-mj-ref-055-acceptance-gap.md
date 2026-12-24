# MJ-REF-055 (#466): applied dates, variant labels, history-preserving corrections and recorder browser test

Result: **PARTIAL** for the issue overall; the four gaps listed after PR #2037 are addressed
on this slice. Synthetic fixtures only; no submissions or provider calls.

## Tested revision

- Source and tests: `95f14f736a14d6fd4f12e09a04f011a545294f4b` on branch
  `MulattoTech/466-outcome-acceptance-gap`, based on `origin/main`
  `3f484b8e0e41ec9ab6374abe10056f7f4edbeb3b` (includes merged PR #2052). This review follow-up
  includes migration reparenting `dae492e852bd3a7dbc8e235657ef4e86467cab87`; earlier
  feature/history source commits include `15578258284e5c8a2b6fb16ce8bd1e73e5dca0df` and
  `e2eb0bac2a0b5258d034a496161d89f511878142`. The screenshots remain the comparable UI states
  because these follow-ups do not change the bound-panel layout.
- This evidence file is a documentation-only follow-up commit; no source changed after the
  tested revision above.

## Migration

- Added revision `20261224ro01` in
  `migrations/versions/20261224ro01_resume_outcome_history.py`, parent (down revision)
  `20261223ak01` after merging `origin/main` `3f484b8e0e41ec9ab6374abe10056f7f4edbeb3b`
  (which contains PR #2052's `20261223ak01`). PR #2087's `20261224jd01` chains on
  `20261224ro01`, so **#2076 must merge first and #2087 second**; on this branch alone the
  single head is `20261224ro01`, and after both merge the single head is `20261224jd01`.
- The main migration test `tests/integration/test_application_kit_manifest_migration_465.py`
  now derives the current single head dynamically and asserts `20261223ak01` remains an
  ancestor instead of asserting it is the head or the post-refusal version; the populated
  downgrade refusal error and unchanged Alembic version checks remain intact.

## Changed behaviour

- **Applied date.** The recording control sends the explicit calendar day `applied_on` together
  with the local `timezone_offset_minutes` and the current report timestamp `reported_at`.
  The service validates the day against the user's local today when the offset is present (and
  permits one UTC day of tolerance for legacy callers that sent local today as UTC midnight),
  so a user ahead of UTC can save their local today. Readback exposes `applied_on`; the
  analytics time window filters bindings by that calendar day rather than by a UTC-inferred
  report timestamp.
- **Distinct variant labels.** The analytics service assigns each version a stable, distinct
  label derived from its variant identity (`Resume variant <8 hex>` or
  `Document-scoped variant <8 hex>`), and the Analytics table renders those labels with the
  identity-unavailable warning separate.
- **History-preserving corrections and retractions.** `resume_outcome_bindings` now keeps an
  explicit `revision`, `retracted_at` tombstone and `applied_on` day; `resume_outcome_events`
  keeps `revision` and `retracted_at`; new `resume_outcome_revisions` rows archive the prior
  snapshot on every correction and retraction. Corrections update the active revision instead
  of discarding the previous values; retractions keep the original binding/event rows as
  tombstones and exclude them from analytics, campaign analytics, readback and profile backup
  export. Re-reporting after a retraction revives the active row with a new revision while the
  old revision/tombstone history remains. Retraction and correction write value-free audit
  events (`RESUME_OUTCOME_BINDING_CORRECTED`, `RESUME_OUTCOME_BINDING_RETRACTED`,
  `RESUME_OUTCOME_EVENT_CORRECTED`, `RESUME_OUTCOME_EVENT_RETRACTED`) whose payloads contain
  only schema/version metadata, record kind and revision (plus the standard safe application
  context/subject snapshot), never document ids, dates, outcome kinds, request ids or hashes.
- **Non-REAL retraction.** Retracting an existing report no longer calls the REAL-only guard:
  a report saved while the application was REAL can still be retracted after the application
  is later marked `MOCK` or `EXTERNAL_REPORTED`, while creating new reports on non-REAL
  applications remains refused (422 `RESUME_OUTCOME_NOT_REAL`). Binding/event corrections
  restore the same REAL-only guard; only retraction is exempt. The recording control offers a
  direct retraction action for non-REAL applications without reading or saving new reports.
- **Restore and revival review fixes.** Backup export includes `applied_on`; new exports
  must carry a valid calendar day and restore carries it into the restored binding so the
  analytics window is unchanged after restore. Old schema-2 backups whose outcome binding row
  predates `applied_on` remain restorable: when `applied_on` is absent on a schema-2 backup,
  both restore validation layers derive the UTC calendar day from the binding's `reported_at`
  date (matching the migration's backfill of existing rows). This keeps older valid backups
  recoverable because #466 does not require rejecting them; a present `applied_on` that is
  null, malformed, future, or missing on a non-schema-2 backup still fails closed. Covered by
  `test_schema2_backup_without_applied_on_restores_derived_day` and the forged-field refusal
  test. Revival after a retraction archives the tombstoned revision snapshot before
  incrementing the active revision. A negative timezone offset with `applied_on` omitted
  derives the legacy UTC day without rejecting the current UTC day as future.
- **Headless recorder browser test.** `tests/browser/test_resume_outcome_recorder_connected.py`
  drives the mounted recording control in headless Chromium: save with a chosen applied date,
  record an outcome, correct the applied date, observe the analytics window move, correct and
  retract outcomes, retract the resume report, re-report after retraction, and verify a user in
  `Pacific/Kiritimati` (UTC+14) can save their local today.

## Checks on review-fix revision (Windows, Python 3.12, SQLite, synthetic fixtures)

| Check | Result |
| --- | --- |
| `python -m pytest -q tests/integration/test_application_kit_manifest_migration_465.py tests/integration/test_migration_graph.py tests/integration/test_resume_outcome_backup_restore.py` | 11 passed, 13 subtests passed |
| `python -m pytest -q tests/unit/test_profile_restore.py -k 'outcome or applied or restore_plan or invalid'` | 3 passed, 12 subtests passed (16 deselected) |
| `git diff --check` | PASS |
| `python -m tools.verification.commit_provenance --commit 95f14f736a14d6fd4f12e09a04f011a545294f4b` | PASS |
| PostgreSQL retry suite `tests/integration/test_resume_outcome_retries_postgres.py` | NOT_RUN: needs `MJOBS_TEST_POSTGRES_URL` and a fixture slot |
| Gitleaks local scan | NOT_RUN: gitleaks is not run as a local binary; CI secret scan remains the gate |
| Hosted `CI / required`, independent review, full suites | NOT_RUN |

## Earlier checks at `15578258284e5c8a2b6fb16ce8bd1e73e5dca0df` (historical; rerun subsets above)

| Check | Result |
| --- | --- |
| `python -m pytest -q tests/integration/test_resume_outcome_observations.py tests/integration/test_resume_outcome_backup_restore.py` | 33 passed, 17 subtests passed |
| `python -m pytest -q tests/integration/test_profile_restore.py tests/unit/test_profile_restore.py tests/integration/test_data_export_flow.py tests/integration/test_campaign_analytics_funnel.py tests/integration/test_audit_history.py tests/integration/test_board_drain_migration_merge.py` | 64 passed, 40 subtests passed |
| `npm --prefix apps/web run test -- resume-outcome` | 17 passed (2 files) |
| `npx eslint src/resume-outcome-recorder.tsx src/resume-outcome-recorder.test.tsx src/resume-outcome-analytics.tsx src/resume-outcome-analytics.test.tsx` | PASS |
| `npm --prefix apps/web run typecheck` | PASS |
| `npm --prefix apps/web run build` | PASS |
| `python -m pytest -q -rs tests/browser/test_resume_outcome_recorder_connected.py tests/browser/test_resume_outcome_analytics_connected.py` | 2 passed |
| `python -m tools.verification.progress validate` | PASS |
| `python -m tools.verification.catalogue` | PASS |
| `git diff --check` | PASS |
| `python -m tools.verification.commit_provenance --commit 15578258284e5c8a2b6fb16ce8bd1e73e5dca0df` | PASS |

## UI/UX evidence

Headless Chromium against a temporary local fixture server on a bound loopback port (ephemeral,
not 18801), synthetic data, light theme. Compared states: a saved resume report with one
reported outcome in the application-details recorder panel, and the Analytics table with two
distinct resume-text variants.

- Desktop viewport `1365x1000`; mobile viewport `390x844`.
- Before: `docs/design/screenshots/466-acceptance-gap/before/recorder-desktop.png`,
  `recorder-mobile.png`, `analytics-desktop.png`.
- After: `docs/design/screenshots/466-acceptance-gap/after/recorder-desktop.png`,
  `recorder-mobile.png`, `analytics-desktop.png`.
- Design guidance loaded (`frontend-design`, `impeccable` with `operate.md` and `craft-floor.md`);
  this is a narrow Operate-mode refinement preserving the existing MJobs panel and analytics
  table vocabulary.

## Remaining

- Prerequisite `MJ-REQ-121` remains PARTIAL in the repository acceptance ledger, so #466 stays
  open/PARTIAL until the integration owner reconciles acceptance.
- Profile backup/restore deliberately exports only active outcome rows so retracted reports are
  not resurrected; the local revision/tombstone rows stay in the source database. The
  PostgreSQL retry suite and hosted checks are not run here.
