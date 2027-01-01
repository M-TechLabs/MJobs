# MJ-REF-050 / issue #461 — sustained bounded inbox restart and durable replay

Result: **PARTIAL**. Issue #461 remains OPEN and PR #2344 uses `Refs #461` only.
No issue closure, canonical acceptance-matrix promotion, queue action or merge
decision is claimed.

## Base, candidate and scope

- Live protected main rechecked from the canonical remote and present locally:
  `8cdb6f40857610f7ea06def7b647aec585210f02`.
- PR #2344 head before this update from the canonical remote:
  `9118c894272fb048cfa2dc39de8c541edc0f208b` on
  `MulattoTech/sweep-1250-461`; the prior runtime/test source commit remains
  `8f4bae0ee26be9e793c6b3d7cacd9f252ec71e26` (tree
  `a6f5ab0809d4c1cdc8b3104f792ae761cd8c0afc`).
- Tested source/test commit for this slice:
  `0e764f28b22bd88be16850443e32c31d8285686f` (tree
  `dafb01ddeb57dc4f16305138ca5368bb18635e14`), a non-force child of
  `9118c8942`. Changes since `8f4bae0ee` are only the new integration test
  `tests/integration/test_daily_review_inbox_sustained_bounded_461.py` and the
  prior docs-only evidence record; no runtime source bytes changed.
- Ownership/overlap check repeated: only PR #2344 lists daily-review-inbox
  files among open PRs apart from held #2299 UI/CSS/unit-test and stale #1964
  route diff; neither held path nor #300/#460 was edited.

## Requested exact regressions and sustained bounded-inbox case

1. Exact revision/replay regressions from `8f4bae0ee` were run first at
   `9118c894` and passed: `test_later_invalid_revision_does_not_mask_earlier_valid_material_change`
   and `test_replay_reads_back_durable_decision_when_job_leaves_candidate_scan`
   -> **2 passed**. They remain included in the focused suite below.
2. Added the eligible sustained bounded-inbox restart/replay case
   `tests/integration/test_daily_review_inbox_sustained_bounded_461.py`:
   `test_eligible_sustained_bounded_inbox_replays_across_process_restart_and_scan_departure`.
   Three separate headless Python processes share one temporary synthetic
   SQLite database in FIXTURE mode with blocked SMTP/notification/provider
   paths. The fixture seeds a target material-change job plus 29 newly matched
   peers (bounded limit 25 with `has_more=true`), records REVIEWED and SNOOZED
   decisions with immediate idempotent replay and conflict refusal, then pushes
   the departed profile's decided target out of the 500-row bounded candidate
   scan (500 higher-scored rows, `candidate_scan_truncated=true`). Two fresh
   processes prove the same explicit cutoff, deterministic bounded batch,
   persisted decisions, replay readback for both in-scan and scan-departed
   targets, exact `DAILY_REVIEW_JOB_NOT_SELECTED` / `DAILY_REVIEW_JOB_NOT_ELIGIBLE`
   refusals for new requests, conflict refusal, a further peer decision
   surviving another restart, identical audited decision payloads (3 events,
   no duplicates), and unchanged business/application/operation/document/
   attempt state. No actionable product-code gap was found; no runtime source
   was changed for this case.

## Executed checks at exact tested commit 0e764f28b

- Environment: protected
  `H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree H:\DEV\Orca\workspaces\MJobs\dsh-0205-2344 -ExpectedHead 0e764f28b22bd88be16850443e32c31d8285686f -CheckOnly`
  -> PASS (isolated Python 3.12.10, `No broken requirements found.`).
- Exact revision/replay regressions at `9118c894`:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider "tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_later_invalid_revision_does_not_mask_earlier_valid_material_change" "tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_replay_reads_back_durable_decision_when_job_leaves_candidate_scan"`
  -> **2 passed**.
- New sustained case:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_daily_review_inbox_sustained_bounded_461.py`
  -> **1 passed**.
- Focused Python at `0e764f28b`:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_daily_review_inbox.py tests/unit/test_daily_review_inbox_future_cutoff_461.py tests/unit/test_daily_review_overflow_461.py tests/integration/test_daily_review_inbox_routes_461.py tests/integration/test_daily_review_inbox_future_cutoff_461.py tests/integration/test_daily_review_inbox_window_bounds_461.py tests/integration/test_daily_review_inbox_digest_reopen_461.py tests/integration/test_daily_review_inbox_process_restart_461.py tests/integration/test_daily_review_inbox_sustained_bounded_461.py`
  -> **58 passed, 4 subtests passed**.
- Repository validators at `0e764f28b`: `python -m tools.verification.catalogue`
  PASS; `progress validate` PASS; `progress_dashboard --check` CURRENT;
  `commit_provenance --commit 0e764f28b` PASS (1 source file);
  `git diff --check` clean.
- Source-identical heavy evidence retained from `8f4bae0ee` (runtime source
  bytes unchanged): guarded PostgreSQL 17
  `tests/integration/test_daily_review_inbox_postgres_461.py` -> **4 passed**;
  mounted headless Chromium
  `tests/browser/test_daily_review_inbox_connected_461.py`
  `tests/browser/test_daily_review_inbox_interactions_461.py` ->
  **5 passed, 6 subtests passed**; focused locked-dependency web 7 files ->
  **72 passed**, ESLint/tsc/Vite build PASS. These were not rerun for this
  test-only/docs-only delta; fresh exact-head hosted checks remain separate.

## Per-criterion evidence and remaining gates

1. Bounded daily batch with explicit cutoff/timezone: existing unit, route,
   PostgreSQL, web-module and mounted browser coverage plus the new bounded
   limit/scan-departure sustained restart case at exact head.
2. Canonical dedupe and retained reviewed/snoozed decisions across retries and
   restart: existing unit/route/digest-reopen/process-restart/PostgreSQL/browser
   coverage plus the new three-process sustained restart, scan-departure
   readback, peer-decision persistence and replay/conflict assertions.
3. Rationale, source/date evidence, unknowns and no submission: unchanged
   existing web/mounted/browser coverage at exact head plus the new case's
   material-change target evidence/unknowns and empty side-effect tables; no
   application or operation state was written.

Remaining gates handed to Lead:

- Fresh independent non-author exact-head GO on the PR head after this
  docs-only record (the tested source/test tree is `0e764f28b`; prior
  reviews/scans bind older heads only).
- Normal PR CI secret scan, security/dependency and hosted required checks on
  the new pushed head (no local scan, manual rerun, audit label or queue
  action was used).
- Issue #461 remains PARTIAL because required queue foundations remain
  incomplete (MJ-PR-031/032/051/053 QUEUED, MJ-PR-055 IN_PROGRESS;
  MJ-PR-148/149 MERGED) and owner acceptance is separate.
- Unmerged scheduled digest lineage and shared discovery/scheduler wiring remain
  out of scope; held #2299 UI and other owners' paths untouched.
- Full local suite, deployed runtime, Redis, real notifications/providers,
  scheduled email/send and deployed OS service restart remain NOT_RUN; the
  restart proof remains synthetic multi-process SQLite fixtures.
