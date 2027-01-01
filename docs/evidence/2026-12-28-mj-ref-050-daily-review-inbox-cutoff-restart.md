# MJ-REF-050 / issue #461 — daily review inbox cutoff and restart readback

Result: **PARTIAL**. Issue #461 remains OPEN; the PR uses `Refs #461` only.
No issue closure or canonical acceptance-matrix promotion is claimed.

## Base, candidate and reconciliation

- Protected main verified live from the canonical GitHub branch endpoint and
  fetched locally: `c556cfebc14ad62e61aab27ef839063f17a1f5f4`.
- Published PR #2344 draft head before this update:
  `7bce71882eeb5c035a8219a81cf416fecf077cdb` on
  `MulattoTech/sweep-1250-461`.
- Tested source/test commit:
  `43dd904f3e59c94e948155a643d218de04f14512` (tree
  `0b33a71aa29673d38dff825bbeaebf4ac68d8c68`), parent merge
  `ba05b25fe0103f7d11cf7fabbce5d8b33a7f9cb5`.
- Ancestry: the tested commit is a non-force fast-forward descendant of both
  remote draft head `7bce7188` and protected main `c556cfeb`; the existing
  local successor `7c78d5d54253da012f7b2ff7036ccff719843ed7` and published
  `7bce7188` histories are preserved. No force push, remote metadata change,
  queue action, or audit label was used by this update.

## Composed reviewed changes

- Daily-review backend cutoff/overflow/window-bound/material-revision fixes
  composed from independently reviewed local commits `7fdb08867`,
  `717205e07`, `8f0cd99ed`, `7802f9d13`, `e6195cee3` (local scoped GO
  `ctx_1afce7e9c601` on `717205e0`, doc GO `ctx_014f751c29bc` on `8f0cd99e`):
  - future local-day or midnight-boundary requests clamp to a zero-length
    non-inverted cutoff window instead of returning `cutoff_end < cutoff_start`;
  - unrepresentable date/time windows and extreme snooze timestamps fail closed
    (`422 DAILY_REVIEW_REQUEST_INVALID`) instead of crashing or writing;
  - material-change revision lookup uses a padded UTC window, pages completely
    over `(job_id, sequence)`, and selects the latest valid in-window UTC
    revision rather than a lexical/sequence-only result.
- Reviewed process-restart regression added unchanged from `be7857675`: two
  separate headless Python processes share one synthetic SQLite database and
  prove canonical dedupe, persisted REVIEWED/SNOOZED decisions, idempotent
  replay, conflict refusal, unchanged cutoff readback and zero application /
  operation / document / attempt / notification side effects across a real
  process restart.
- Reviewed eligibility additions added from `2aff57879` (local GO
  `ctx_603b5feeaab4`): unscored tail past the 500-row scan limit does not mark
  `candidate_scan_truncated`; snooze expiry reselects the saved decision,
  supersedes with REVIEWED, refuses a new decision as
  `DAILY_REVIEW_JOB_NOT_SELECTED`, and replays both requests after reopen.
- Mounted browser fixture extended with
  `test_persisted_daily_batch_cutoff_and_decisions_read_back_across_api_restart`:
  with a frozen synthetic clock, reviews and snoozes two canonical jobs through
  the mounted UI, stops the API/store, reopens the same SQLite database,
  starts a fresh API server, and verifies the same day/timezone/cutoff window,
  profile version, deterministic empty batch, foreign-profile isolation, and
  persisted decisions without any application/operation side effects.

## Focused and affected checks at tested source commit 43dd904f3

- Before the backend fix, the newly added focused regressions on the prior tree
  failed 10 tests (future local-day inverted cutoff x3, overflow/date bounds x5,
  window-bound 422 x2) with 2 passing; the process-restart regression passed.
- After the fix:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_daily_review_inbox.py tests/unit/test_daily_review_inbox_future_cutoff_461.py tests/unit/test_daily_review_overflow_461.py tests/integration/test_daily_review_inbox_routes_461.py tests/integration/test_daily_review_inbox_future_cutoff_461.py tests/integration/test_daily_review_inbox_window_bounds_461.py tests/integration/test_daily_review_inbox_digest_reopen_461.py tests/integration/test_daily_review_inbox_process_restart_461.py`
  -> **55 passed, 4 subtests passed in 13.64s**.
- Guarded PostgreSQL 17 (pinned image digest, disposable loopback database,
  `512MiB`, `1 CPU`, `256 pids`, TTL 15 minutes, owned cleanup verified):
  `.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --max-fixtures 2 --ttl-minutes 15 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_daily_review_inbox_postgres_461.py`
  -> **4 passed in 7.80s**; container `mjobs-fixture-6f9ed6532a06` disposed;
  heavy lane released with `guard_exit=0`.
- Mounted headless Chromium:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/browser/test_daily_review_inbox_connected_461.py tests/browser/test_daily_review_inbox_interactions_461.py`
  on fresh `apps/web/dist` -> **5 passed, 6 subtests passed in 33.80s**;
  loopback-only synthetic SQLite, no containers, unexpected writes or external
  requests; heavy lane released with `test_exit=0`.
- Focused web:
  `npm --prefix apps/web test -- src/daily-review-inbox-mounted-461.test.tsx src/daily-review-inbox-interactions-461.test.tsx src/daily-review-inbox-readback-461.test.tsx src/daily-review-inbox-digest-461.test.tsx src/daily-review-inbox-connected.test.tsx src/daily-review-inbox.test.tsx src/review-queue-ledger.test.tsx`
  -> **7 files, 72 passed**.
- Web lint/typecheck/build on lock-matched deps (`package-lock.json` SHA-256
  `9c0a91da46b380487e7341c33ac98eb7f783167cd12700936f9ed9b37beafa6c`):
  focused ESLint 9 files -> 0 findings; `tsc --noEmit` -> exit 0;
  `vite build` -> exit 0 (assets `index-CQcYaQye.css`,
  `index-CFzIVl7F.js`; large-chunk advisory only).
- `git diff --check` clean. Commit provenance checked for source commits.

## Per-criterion evidence at exact tested source commit

1. Bounded daily batch with explicit cutoff/timezone: PASS — existing unit,
   route, PostgreSQL, digest-module and mounted browser coverage plus new
   future-local-day clamp, overflow/date-bound, window-bound and API-restart
   cutoff readback assertions.
2. Canonical dedupe and reviewed/snoozed decisions across retries/restart:
   PASS — unit/route/digest reopen/process-restart/PostgreSQL/browser coverage,
   including persisted decisions across SQLite reopen and a fresh child process,
   idempotent replay/conflict refusal, snooze-expiry reselection and mounted API
   restart readback.
3. Rationale, source/date evidence, unknowns and no application submission:
   PASS — isolated web digest, mounted and browser coverage; blocked SMTP,
   notification runner and provider paths; unchanged canonical/application/
   operation state.

## Remaining gaps and holds

- Full local suite, deployed runtime, hosted `CI / required` on the new head,
  Redis, real notifications/providers, scheduled email/send, and deployed OS
  service restart remain NOT_RUN. The process-restart proof is a synthetic
  two-process SQLite fixture, not a deployed runtime proof.
- The unmerged scheduled digest lineage (`9f73eee02`/`6aba2477f`/`d07216a1a`/
  `442882a4d`/`07aac5551`) and shared discovery/scheduler wiring remain out of
  this PR; no speculative patch or shared-wiring edit was made.
- Issue #461 / MJ-REF-050 remains PARTIAL because required queue foundations
  remain incomplete (MJ-PR-031/032/051/053 QUEUED, MJ-PR-055 IN_PROGRESS;
  MJ-PR-148/149 MERGED) and owner acceptance is separate.
- Held/other paths untouched: PR #2299 (`apps/web/src/daily-review-inbox.tsx`,
  CSS and unit test), PR #1964 and other open PRs whose stale diffs list inbox
  paths; their current heads matched the prior base content for backend/routes/
  browser tests during overlap check. No remote metadata, scan, queue, audit
  label, settings, secret, paid feature, external submission or GUI action was
  performed by this worker.
- Independent exact-head review, PR CI secret scan / hosted fallback, ready
  mark, queue and merge remain separate gates for Lead.
