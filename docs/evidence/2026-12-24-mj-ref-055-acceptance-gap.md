# MJ-REF-055 (#466): applied dates, variant labels, history-preserving corrections and recorder browser test

Result: **PARTIAL** for the issue overall; the four gaps listed after PR #2037 are addressed
on this slice. Synthetic fixtures only; no submissions or provider calls.

## Tested revision

- Source and tests: `15578258284e5c8a2b6fb16ce8bd1e73e5dca0df` on branch
  `MulattoTech/466-outcome-acceptance-gap`, based on `origin/main`
  `5da895f515d39ac8ee535070b563b12401799aad`. The prior history/timezone source commit is
  `e2eb0bac2a0b5258d034a496161d89f511878142`; the screenshots remain the comparable UI states
  because these follow-ups do not change the bound-panel layout.
- This evidence file is a documentation-only follow-up commit; no source changed after the
  tested revision above.

## Migration

- Added revision `20261224ro01` in
  `migrations/versions/20261224ro01_resume_outcome_history.py`, parent (down revision)
  `20261222au01` (current `origin/main` head). Queued PR #2052 adds `20261223ak01`, which this
  slice does not edit or depend on. PR #2052 was still open at the time of this report, so the
  migration has not been reparented yet; reparent onto `20261223ak01` after #2052 merges.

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
- **Restore and revival review fixes.** Backup export includes `applied_on`, and both restore
  validation layers require a valid calendar day and carry it into the restored binding so the
  analytics window is unchanged after restore. Revival after a retraction archives the
  tombstoned revision snapshot before incrementing the active revision. A negative timezone
  offset with `applied_on` omitted derives the legacy UTC day without rejecting the current UTC
  day as future.
- **Headless recorder browser test.** `tests/browser/test_resume_outcome_recorder_connected.py`
  drives the mounted recording control in headless Chromium: save with a chosen applied date,
  record an outcome, correct the applied date, observe the analytics window move, correct and
  retract outcomes, retract the resume report, re-report after retraction, and verify a user in
  `Pacific/Kiritimati` (UTC+14) can save their local today.

## Checks (Windows, Python 3.12, Node 27, SQLite, synthetic fixtures)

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
| PostgreSQL retry suite `tests/integration/test_resume_outcome_retries_postgres.py` | NOT_RUN: needs `MJOBS_TEST_POSTGRES_URL` and a fixture slot |
| Gitleaks local scan | NOT_RUN: gitleaks is not run as a local binary; CI secret scan remains the gate |
| Hosted `CI / required`, independent review, full suites | NOT_RUN |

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
