# MJ-REF-055 (#466): applied dates, variant labels, corrections and recorder browser test

Result: **PARTIAL** for the issue overall; the four gaps listed after PR #2037 are addressed
on this slice. Synthetic fixtures only; no submissions, provider calls or schema migration.

## Tested revision

- Source and tests: `4c78bc7bdad690bbd93a125ebbec5bbf3638bc91` on branch
  `MulattoTech/466-outcome-acceptance-gap`, based on `origin/main`
  `5da895f515d39ac8ee535070b563b12401799aad`.
- This evidence file and the screenshots are a documentation-only follow-up commit; no source
  changed after the tested revision above.

## Changed behaviour

- **Applied date.** The recording control asks for the date the user applied or used the resume
  and stores that UTC day as the report timestamp instead of saving the current time. Readback
  exposes the derived `applied_on` day. The analytics time window therefore follows the applied
  date, not when the row happened to be saved.
- **Distinct variant labels.** The analytics service assigns each version a stable, distinct
  label derived from its variant identity (`Resume variant <8 hex>` or
  `Document-scoped variant <8 hex>`) without exposing the full variant id or raw digest. The
  Analytics table renders those labels and keeps the identity-unavailable warning separate.
- **Correcting or retracting reports.** Added `PATCH`/`DELETE` endpoints for the resume binding
  and individual outcome reports, backed by service functions with the existing REAL-only,
  profile-scoped, document-kind and future-time validation. Correction can change the resume
  revision, applied date, outcome kind or observation time; retraction deletes the named report
  and a retracted binding also clears its outcomes. The recording control exposes inline
  correct/retract actions with explicit confirmation before destructive retractions. No schema
  migration was required; backup/restore continues to carry the same stored columns and
  retracted rows are absent.
- **Headless recorder browser test.** `tests/browser/test_resume_outcome_recorder_connected.py`
  drives the mounted recording control in headless Chromium: save with a chosen applied date,
  record an outcome, correct the applied date, observe the analytics window move, correct the
  outcome, retract it, retract the resume report, and re-report after retraction. The connected
  analytics test was updated for the new variant label.

## Checks (Windows, Python 3.12, Node 27, SQLite, synthetic fixtures)

| Check | Result |
| --- | --- |
| `python -m pytest -q tests/integration/test_resume_outcome_observations.py tests/integration/test_resume_outcome_backup_restore.py` | 27 passed, 12 subtests passed |
| `npm --prefix apps/web run test -- resume-outcome` | 16 passed (2 files) |
| `npx eslint src/resume-outcome-recorder.tsx src/resume-outcome-recorder.test.tsx src/resume-outcome-analytics.tsx src/resume-outcome-analytics.test.tsx` | PASS |
| `npm --prefix apps/web run typecheck` | PASS |
| `npm --prefix apps/web run build` | PASS |
| `python -m pytest -q -rs tests/browser/test_resume_outcome_recorder_connected.py tests/browser/test_resume_outcome_analytics_connected.py` | 2 passed |
| `python -m tools.verification.progress validate` | PASS |
| `python -m tools.verification.catalogue` | PASS |
| `git diff --check` | PASS |
| `python -m tools.verification.commit_provenance --commit 4c78bc7bdad690bbd93a125ebbec5bbf3638bc91` | PASS |
| PostgreSQL retry suite `tests/integration/test_resume_outcome_retries_postgres.py` | NOT_RUN: needs `MJOBS_TEST_POSTGRES_URL` and a fixture slot |
| Gitleaks local scan | NOT_RUN: gitleaks is not run as a local binary; CI secret scan remains the gate |
| Hosted `CI / required`, independent review, full suites | NOT_RUN |

## UI/UX evidence

Headless Chromium against a temporary local fixture server on a bound loopback port (ephemeral,
not 18801), synthetic data, light theme. Compared states: a saved resume report with one
reported outcome in the application details recorder panel, and the Analytics table with two
distinct resume text variants.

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
- PostgreSQL retry coverage and hosted checks are not run here; no migration revision was added.
