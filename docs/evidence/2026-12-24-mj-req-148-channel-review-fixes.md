# MJ-REQ-148 channel review fixes and post-merge verification

Issue #149; implementation was merged by PR #1966 from branch `MulattoTech/dsh-149`.
PR #2168 records this evidence update. Reviewed head
`bc298c72ded80bc2a5648d3c6f9fc4547342ca6c`; fix source commit
`b11ff84f85de67452732e896e2301a21e1493aef`. Disposition: **PARTIAL**. Canonical
status remains PARTIAL; PR #2168 updates its evidence pointer and verification note.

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

## Follow-up review fix (head 823d21382)

Reviewed head `823d21382273e89b8f438c244846f5f02ef7159e`; fix source commit
`a57839b534047b3133a9c9b49b3ee4b84400763a`.

- `apps/api/daily_review_inbox_routes.py`: per-job attention timestamps now
  aggregate with max across every active channel application instead of
  overwriting `result[job_id]` with each application row's own latest time, so
  a newer blocker is never reported with an older time or dropped from the
  daily inbox.
- Regression test: `test_attention_keeps_latest_blocker_across_channel_applications`
  in `tests/integration/test_daily_review_inbox_routes_461.py` creates two
  channel applications for one job with blockers at 16:50 and 16:00 and asserts
  the inbox reports 16:50.
- Verification: targeted headless pytest on Windows
  (`tests/integration/test_daily_review_inbox_routes_461.py`,
  `tests/unit/test_daily_review_inbox.py`): 26 passed; `git diff --check` PASS;
  commit provenance PASS on `a57839b534047b3133a9c9b49b3ee4b84400763a`.
  PostgreSQL, Redis, browser/Chromium E2E, live providers, full suites and
  hosted checks remain NOT_RUN; external submission remains OFF.

## Post-merge exact-main verification

- PR #1966 merged as `c37c4925b895086b57c24e81a6a7c9b43b9ff9e6` on
  2026-12-25. On that exact `origin/main` revision, targeted headless Windows
  pytest ran `tests/unit/test_application_channels_148.py`,
  `tests/unit/test_application_channels_migration_148.py`,
  `tests/integration/test_distinct_application_channels_148.py`, and
  `tests/integration/test_daily_review_inbox_routes_461.py`: **29 passed** in
  24.39 seconds.
- Hosted merge-group run [51757387336](https://github.com/M-TechLabs/MJobs/actions/runs/51757387336)
  and push run [51759812560](https://github.com/M-TechLabs/MJobs/actions/runs/51759812560)
  both completed successfully on this exact main SHA. The merge-group run passed
  the full Python unit/integrity checks, web tests and build, policy/docs checks,
  all eight PostgreSQL/Redis integration shards, and disposable Compose mock
  E2E including browser-integrated UI acceptance. The push run reported
  `CI / required` success; heavy jobs were skipped for that push event.
- Still NOT_RUN: PostgreSQL upgrade over existing data and downgrade specifically
  for migration `20261223ac01`, channel-specific browser E2E, and live providers.
  Requirement status remains PARTIAL because bulk `ALL_DISTINCT` fan-out and
  frontend policy/channel UI remain incomplete.
- External application submission remains OFF. Issue #149 remains open.

## Provenance correction

Commit `20eafe21507e3b463592821fbced4c83d0faf01e` was created at
`2026-12-25T09:10:20Z`; its `UTC-Date` trailer incorrectly recorded
`2026-12-25T15:00:00Z`. This follow-up documents the correction without
rewriting the published commit.
