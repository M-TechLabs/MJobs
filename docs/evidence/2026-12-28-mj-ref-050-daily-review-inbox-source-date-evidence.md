# MJ-REF-050 / issue #461 — daily review inbox source/date evidence and unknowns

Result: **PARTIAL**. Issue #461 remains OPEN and PR #2344 uses `Refs #461` only.
No issue closure, canonical acceptance-matrix promotion, queue action or merge
decision is claimed.

## Base, candidate and scope

- Protected main live from the canonical remote: `fd49c00a234553d2323cedbd53c5517cadf2f7a0`
  (present locally); PR #2344 base remains `c556cfebc14ad62e61aab27ef839063f17a1f5f4`,
  and main changes since that base touch no daily-review-inbox owned path.
- Starting candidate head: `fee3fc19f1184a38f3c0a72631df189867e67f71` on
  `MulattoTech/sweep-1250-461` (verified live, ready/open).
- This slice keeps prior candidate work intact and changes only owned
  daily-review-inbox API source/tests plus this evidence record:
  `apps/api/daily_review_inbox_routes.py`,
  `tests/integration/test_daily_review_inbox_routes_461.py` and this file.
  The exact pushed head is recorded in the PR #2344 body and worker handoff.

## Criterion walk and concrete gap

- Criterion 2 baseline: `tests/integration/test_daily_review_inbox_process_restart_461.py`
  passed (1 test) and an exploratory restart/cutoff-rollover probe confirmed
  active snoozes stay suppressed on the next local day, replay returns the
  durable decision, old-day cutoff readback is the full previous local day,
  and an expired snooze reselects a new-day material change with its saved
  SNOOZED decision; no product gap was found for retained snoozes/idempotency.
- Criterion 3 gap reproduced on `fee3fc19f`: `_source_evidence` used a single
  `or` chain and accepted any truthy/string posted date. A truthy non-string
  `raw.posted_at` (object/number) masked a later valid `date_posted`,
  `datePosted` or canonical `reported_posted_at`; a whitespace-only or invalid
  posted date was returned as evidence and suppressed the
  `The source-reported posted date is unknown.` unknown.
- Pre-fix command:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider "tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_source_date_evidence_skips_unusable_claims_and_records_unknown_dates"`
  -> **5 failed** subtests (masked non-string, masked invalid, reported
  fallback, blank date, invalid date), **1 passed** aggregate.
- Fix: `_source_posted_at` now selects the first trimmed date string that
  parses via the existing `services.discovery.search_semantics.parse_timestamp`
  (with posting/job observation reference for relative source dates), skipping
  non-strings, blank values and unparseable strings before falling through;
  `_source_evidence` also trims/filters source labels and returns only a
  string-or-null source URL. Valid source-reported dates keep their original
  trimmed text (`2026-12-14` stays `2026-12-14`), and unusable dates yield
  `posted_at: null` plus the explicit unknown.

## Executed checks (SQLite focused; no full suite)

- Environment: `prepare-worker-python.ps1 -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-0205-2344 -ExpectedHead fee3fc19f1184a38f3c0a72631df189867e67f71`
  -> PASS (isolated Python 3.12.10, `No broken requirements found.`).
- New regression post-fix:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider "tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_source_date_evidence_skips_unusable_claims_and_records_unknown_dates"`
  -> **1 passed, 5 subtests passed**.
- Focused Python:
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_daily_review_inbox.py tests/unit/test_daily_review_inbox_future_cutoff_461.py tests/unit/test_daily_review_overflow_461.py tests/integration/test_daily_review_inbox_routes_461.py tests/integration/test_daily_review_inbox_future_cutoff_461.py tests/integration/test_daily_review_inbox_window_bounds_461.py tests/integration/test_daily_review_inbox_digest_reopen_461.py tests/integration/test_daily_review_inbox_process_restart_461.py tests/integration/test_daily_review_inbox_sustained_bounded_461.py`
  -> **59 passed, 9 subtests passed**.
- Repository validators and commit provenance are recorded on the pushed
  head in the PR body/handoff; `git diff --check` clean.

## Remaining gates handed to Lead

- Fresh independent non-author exact-head GO on the pushed head after this
  runtime source change (prior reviews/scans bind older heads only).
- Normal PR CI secret scan, security/dependency and hosted required checks on
  the new pushed head (no local scan, manual rerun, audit label or queue
  action was used).
- PostgreSQL, Redis, Docker and mounted headless Chromium/browser checks are
  NOT_RUN for this new runtime source revision because no named isolated
  heavy lease/admission was held; prior heavy evidence binds older source
  bytes only. Full local suite, deployed runtime, scheduled email/send, real
  notifications/providers and deployed OS service restart remain NOT_RUN.
- Issue #461 stays PARTIAL because required queue foundations remain
  incomplete (MJ-PR-031/032/051/053 QUEUED, MJ-PR-055 IN_PROGRESS;
  MJ-PR-148/149 MERGED); owner acceptance is separate. Held paths including
  #2299 UI, #2269, #2019, #2205 ordering, #300/#460 and queue foundations
  remain untouched; external submission stays OFF.
