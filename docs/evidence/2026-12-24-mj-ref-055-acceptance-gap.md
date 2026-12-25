# MJ-REF-055 (#466): applied dates, variant labels, history-preserving corrections, recorder browser test and migration guards

Result: **PARTIAL** for the issue overall; the acceptance gaps listed after PR #2037 are addressed
on this slice. Synthetic fixtures only; no submissions or provider calls.

## Tested revision

- Current tested source/test revision: `c1564ba685b085c6ce6c0ee01aa66e5a8d1e1705` on branch
  `MulattoTech/466-outcome-acceptance-gap` (merge of `origin/main`
  `f2c030252aadf37a078637a3d9887acf52c613e8`, resolving the stacked migration test conflict and
  reparenting `20261224ro01` onto the new main head `20261222sf01`).
- Validated base: `origin/main` `f2c030252aadf37a078637a3d9887acf52c613e8`.
- Earlier checked revisions include `fc067c1fedb60ee964e0cba7fa741a67715cc409` (applied-date
  downgrade guard), `073cf7c8d6784e236d0c22e62da97e4317c07d51` (retry-fixture schema fix), and
  earlier feature/history/restore source revisions `15578258284e5c8a2b6fb16ce8bd1e73e5dca0df`,
  `e2eb0bac2a0b5258d034a496161d89f511878142`, `95f14f736a14d6fd4f12e09a04f011a545294f4b` and
  `127b9062286595cc07e8ec391eec306946249ec7`; screenshots remain the comparable UI states
  because these follow-ups do not change the bound-panel layout.
- This evidence refresh is a documentation-only follow-up commit; no source changed after the
  tested revision above.

## Migration

- Revision `20261224ro01` in `migrations/versions/20261224ro01_resume_outcome_history.py`,
  parent (down revision) `20261222sf01` after merging `origin/main`
  `f2c030252aadf37a078637a3d9887acf52c613e8`; main's `20261222sf01` chains on `20261223ak01`,
  so the single-head chain is `20261222au01 -> 20261223ak01 -> 20261222sf01 -> 20261224ro01`.
  It adds binding `applied_on`/`revision`/`retracted_at`, event `revision`/`retracted_at`, and
  the `resume_outcome_revisions` table.
- Downgrade refuses before dropping anything when revision history, retraction tombstones, or
  user-chosen `applied_on` values differing from `reported_at`'s UTC day exist. A redundant
  `applied_on` equal to the reported UTC day can still downgrade to the predecessor schema
  without losing a user choice.
- PR #2087 is stacked on this branch and chains `20261224jd01` onto `20261224ro01`, so #2076
  must merge first and #2087 second; on this branch alone the single Alembic head is
  `20261224ro01`, and after both merge (after #2087 syncs current `main`) the single head is
  `20261224jd01`.
- `tests/integration/test_application_kit_manifest_migration_465.py` derives the current single
  head dynamically and asserts `20261223ak01` remains an ancestor while preserving populated
  downgrade refusal and unchanged Alembic version checks; the merge conflict resolution keeps
  main's dynamic single-head/ancestry checks and this branch's explicit single-head assertion.

## Changed behaviour

- **Applied date.** The recording control sends the explicit calendar day `applied_on`, local
  `timezone_offset_minutes` and the current report timestamp `reported_at`. The service validates
  the day against local today when the offset is supplied (with one UTC day of legacy tolerance)
  so a user ahead of UTC can save local today; omitting `applied_on` derives the UTC day without
  rejecting the current UTC day for negative offsets. Readback exposes `applied_on`, and the
  analytics window filters bindings by that calendar day.
- **Distinct variant labels.** Each variant carries a stable distinct label derived from its
  variant identity without exposing raw digests or the full variant id; the Analytics table
  renders those labels with the identity-unavailable warning separate.
- **History-preserving corrections and retractions.** `resume_outcome_bindings` keeps
  `revision`, `retracted_at` and `applied_on`; `resume_outcome_events` keeps `revision` and
  `retracted_at`; `resume_outcome_revisions` archives prior snapshots on correction, retraction
  and revival. Retracted rows remain as tombstones and are excluded from readback, resume
  analytics, campaign analytics and profile backup export. Re-reporting after a retraction
  revives the active row with a new revision while preserving old revisions and tombstones.
  Correction/retraction audit events carry only schema metadata, record kind and revision (plus
  the standard safe application context/subject snapshot), never document ids, dates, outcome
  kinds, request ids or hashes.
- **Validation boundaries.** Creating reports/outcomes requires a REAL application. Corrections
  restore the REAL-only guard; retraction is exempt so existing reports on applications later
  marked `MOCK` or `EXTERNAL_REPORTED` can still be retracted. The recording control offers a
  direct retraction action for non-REAL applications without reading or saving new reports.
- **Restore compatibility.** New backup exports include `applied_on`; both restore validation
  layers require a valid calendar day for new backups and carry it into the restored binding.
  Legacy schema-2 backups whose outcome binding predates `applied_on` remain restorable by
  deriving the UTC day from `reported_at`, matching the migration backfill; present
  null/malformed/future values fail closed.
- **PostgreSQL retry fixture.** `tests/integration/test_resume_outcome_retries_postgres.py`
  supplies `applied_on`, `revision` and `retracted_at` in its raw binding fixture so durable
  history equality still checks every persisted column; the migration table check also asserts
  `resume_outcome_revisions`.
- **Headless recorder browser test.** `tests/browser/test_resume_outcome_recorder_connected.py`
  drives the mounted recording control in headless Chromium: save with a chosen applied date,
  record an outcome, correct the applied date, observe the analytics window move, correct and
  retract outcomes, retract the resume report, re-report after retraction, and save local today
  in a `Pacific/Kiritimati` (UTC+14) context.

## Checks

At `c1564ba685b085c6ce6c0ee01aa66e5a8d1e1705` (merge of `origin/main`
`f2c030252aadf37a078637a3d9887acf52c613e8`):

| Check | Result |
| --- | --- |
| `python -m pytest -q tests/integration/test_application_kit_manifest_migration_465.py tests/integration/test_migration_graph.py tests/integration/test_resume_outcome_observations.py::ResumeOutcomeMigrationTests tests/integration/test_resume_outcome_backup_restore.py` | 14 passed, 13 subtests passed |
| `git diff --check` | PASS |

At `fc067c1fedb60ee964e0cba7fa741a67715cc409`:

| Check | Result |
| --- | --- |
| `python -m pytest -q tests/integration/test_resume_outcome_observations.py::ResumeOutcomeMigrationTests` | 3 passed |
| `python -m pytest -q tests/integration/test_migration_graph.py` | 1 passed |
| `git diff --check` | PASS |
| `python -m tools.verification.commit_provenance --commit fc067c1fedb60ee964e0cba7fa741a67715cc409` | PASS |

At `073cf7c8d6784e236d0c22e62da97e4317c07d51` (after merging `origin/main` `df84bc3fe`):

| Check | Result |
| --- | --- |
| `python -m pytest -q tests/integration/test_resume_outcome_observations.py tests/integration/test_resume_outcome_backup_restore.py` | 34 passed, 17 subtests passed |
| `python -m pytest -q -rs tests/integration/test_resume_outcome_retries_postgres.py` | 5 skipped: no disposable PostgreSQL fixture available (`MJOBS_TEST_POSTGRES_URL` unset; `dev_fixture_guard audit` found none) |
| `python -m tools.verification.commit_provenance --commit 073cf7c8d6784e236d0c22e62da97e4317c07d51` | PASS |

Earlier feature/history source revisions ran targeted resume-outcome integration/backup tests
(33 passed, 17 subtests plus later 34 passed, 17 subtests), affected restore/export/audit/
campaign/migration tests (64 passed, 40 subtests), web resume-outcome tests (17 passed),
targeted eslint/typecheck/build, and the 2 connected headless browser tests. Not run at any
revision: PostgreSQL retry suite without an existing fixture, local gitleaks (Docker-only or
CI secret scan), hosted **CI / required**, independent non-author review, full suites.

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
  not resurrected; local revision/tombstone rows remain in the source database.
- PostgreSQL retry suite, local gitleaks and hosted checks remain NOT_RUN/pending here.
