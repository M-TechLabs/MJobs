# MJ-REQ-148 channel review fixes

Issue #149; draft PR #1966, branch `MulattoTech/dsh-149`. Reviewed head
`bc298c72ded80bc2a5648d3c6f9fc4547342ca6c`; fix source commit
`b11ff84f85de67452732e896e2301a21e1493aef`. Disposition: **PARTIAL**. Canonical
acceptance records are unchanged.

## Findings fixed

- `services/applications/external_capture.py`: removed the legacy-ID fallback
  that bypassed the multi-channel ambiguity guard. When multiple applications
  exist for a job/profile and the resolved route matches none of them, capture
  now raises `ExternalCaptureConflict` (HTTP 409) instead of attaching the
  report to the legacy primary application.
- `apps/api/daily_review_inbox_routes.py`: removed the application row limit
  keyed to `len(job_ids)`. Every channel application across the matched jobs is
  read so blockers on additional applications or other jobs are not truncated.

## Regression tests

- `tests/integration/test_distinct_application_channels_148.py`: two saved
  channel applications plus an external report for an unmatched third route
  returns 409, leaves both applications unchanged, and records no
  `EXTERNAL_APPLICATION_CAPTURE` audit event.
- `tests/integration/test_daily_review_inbox_routes_461.py`: two matched jobs
  with two channel applications each still surface the blocker on the later
  job's second application.

## Verification

- Targeted headless pytest on Windows: `tests/integration/test_distinct_application_channels_148.py`,
  `tests/integration/test_daily_review_inbox_routes_461.py`,
  `tests/integration/test_external_application_capture.py`,
  `tests/unit/test_daily_review_inbox.py`: 38 passed.
- `git diff --check` and commit provenance PASS on source commit
  `b11ff84f85de67452732e896e2301a21e1493aef`.
- NOT_RUN: PostgreSQL migration execution, Redis, browser/Chromium E2E, live
  providers, full unit/integration suites, hosted checks. External submission
  remains OFF.
