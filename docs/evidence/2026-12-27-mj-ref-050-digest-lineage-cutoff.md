# Issue #461 (MJ-REF-050) digest lineage and future-local-day cutoff

Partial local evidence. Refs #461, stays open. No acceptance matrix changed.

## Base and ownership

- Worktree: `H:/DEV/Orca/workspaces/MJobs/paced-0325-461-digest-lineage`
  (isolated branch `MulattoTech/paced-0325-461-digest-lineage`).
- Parent revision: `df945209f01db77d44d4b5dd5bbcfb3079d9cc63`,
  tree `2107338c53e624f697582def38747dd379f7768a`.
- Current `origin/main` reconciled at the same revision; assigned worktree
  clean before this change. Other refs, worktrees, named holds and the
  unmerged #461 candidate branches were left untouched.
- Existing #461 candidate `4639e61642350b47faf73fc7be410fe4c2ec6ab8`
  (`MulattoTech/461-keyset-multipage-oracle`) changes
  `apps/api/daily_review_inbox_routes.py` for material-change pagination,
  DST and non-UTC revision timestamps; the original donor repair did not
  touch that file. The later composition and continuation do; see below.

## Witness lineage

- `b7d029ab9270eea28bda5669964f99f0c17f542e` (parent
  `f9827e91ce3630dee3cd6060690285ff0f8e4134`) is an ancestor of current
  main. It extends `tests/browser/test_daily_review_inbox_connected_461.py`
  with the collector-to-browser review persistence flow.
- `07aac5551a14a294816e68dd4ba31d32c2aeca82` (parent
  `442882a4d11591246d725f975d9ca037bd7596f8`) is not an ancestor of main.
  Its branch chain is `9f73eee02 -> 6aba2477f -> d07216a1a -> 442882a4d ->
  07aac5551`, branching from `c74be0273a19d8bc6309da21f0fbbad6b9e07cea`
  and contained only by `MulattoTech/mjobs-461-mounted-digest-witness`.
  It adds a mounted witness for the unmerged scheduled digest endpoint
  `/profiles/{profile_id}/daily-review-digests` and its `digest_id`,
  `generated_at`, `delivery: IN_APP_ONLY` payload. Current main has no such
  route or scheduled digest UI; its connected inbox reads only
  `/profiles/{profile_id}/daily-review-inbox`. The witness commit records
  runtime `NOT_RUN`, so it is not mainline acceptance evidence.

## Distinct failing case and repair

- Current entrypoints: `build_daily_review_batch` and the normal
  `GET /profiles/{profile_id}/daily-review-inbox` route created by
  `create_daily_review_inbox_router`.
- Missing case: when the server `as_of` precedes the requested local day's
  start (a future local day, or a client/server clock boundary at local
  midnight), `build_daily_review_batch` returned `cutoff_end < cutoff_start`.
  For `day=2026-12-15`, `timezone=UTC`, `as_of=2026-12-14T20:00:00+00:00`
  the prior response had `cutoff_start=2026-12-15T00:00:00+00:00` and
  `cutoff_end=2026-12-14T20:00:00+00:00`. This is distinct from existing
  review, snooze, replay, persisted reopen, DST-in-past-day and
  material-change coverage.
- Repair: `apps/api/daily_review_inbox.py` now clamps the effective cutoff
  end with `end = max(start, min(end, current))`, producing a zero-length
  non-inverted window at local start for an unstarted local day. Selection,
  decisions and snooze semantics are unchanged.
- Added focused new tests:
  `tests/unit/test_daily_review_inbox_future_cutoff_461.py` and
  `tests/integration/test_daily_review_inbox_future_cutoff_461.py`.

## Executed checks

- Pre-repair targeted new tests on parent `df945209f`: 3 failed in 1.52s,
  showing `cutoff_end` before `cutoff_start` for UTC, DST-local-day and
  route-entry cases.
- Post-repair targeted run with pinned `H:/DEV/MJobs/.venv/Scripts/python.exe`
  (Python 3.12.10, pytest 9.0.3), `FREE_PHYS_GB=24.12`:
  `python -m pytest -q -p no:cacheprovider
  tests/unit/test_daily_review_inbox_future_cutoff_461.py
  tests/integration/test_daily_review_inbox_future_cutoff_461.py
  tests/unit/test_daily_review_inbox.py
  tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_local_day_window_uses_timezone_and_dst_end_when_request_is_after_the_day`
  passed (19 passed in 2.58s).
- `py_compile` of the new test files and `git diff --check` passed.
- `python -m tools.verification.commit_provenance --commit HEAD` is checked
  after committing.

## Remaining gaps

- Intended scheduled digest lineage (route, generator, UI window retention
  and mounted scheduled witness) is unmerged and unverified on main; the
  coordinator must decide whether to reconcile/merge it separately.
- PostgreSQL concurrency, browser/built-UI execution, actual collection and
  deployment acceptance, live provider/restart behavior, Docker Gitleaks
  scan (no Docker grant here), hosted CI / required and independent review
  remain NOT_RUN. Issue #461 remains PARTIAL.

## Later local composition and overflow continuation

The donor evidence above describes its original parent and tests. Commit
`7802f9d1312d476b255fdec749b31c7051825fd7` combined that cutoff donor with
the material-revision route and tests from `4639e61642350b47faf73fc7be410fe4c2ec6ab8`.
Subsequent commits through `717205e0782c5ec5c80e9bea1807b2b8c46243cf` also
change `apps/api/daily_review_inbox_routes.py`, bounding request windows and
handling extreme dates in revision lookup. The donor checks above do not
certify these later changes.

At `717205e`, unrepresentable local-day windows and unrepresentable `as_of`
UTC conversions raise `ValueError`; unrepresentable stored event timestamps
are ignored. An unrepresentable snooze timestamp is rejected with HTTP 422
`DAILY_REVIEW_REQUEST_INVALID` without writing decision events. Route window
tests cover invalid extreme request dates separately. These are local synthetic
unit and SQLite route checks, not provider or deployment proof.

On exact source `717205e`, the following targeted run completed on 2026-12-27
before 13:52 UTC with Python 3.12.10 and pytest 9.0.3, returning 36 passed and
4 subtests passed:

```text
H:/DEV/MJobs/.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_daily_review_overflow_461.py tests/integration/test_daily_review_inbox_routes_461.py tests/integration/test_daily_review_inbox_window_bounds_461.py tests/unit/test_daily_review_inbox_future_cutoff_461.py tests/integration/test_daily_review_inbox_future_cutoff_461.py
```

This follow-up changes only this evidence document. The scheduled digest
`07aac5551a14a294816e68dd4ba31d32c2aeca82` and holds #1964 and #2299 remain
separate. No secret scan was run. Issue #461 remains PARTIAL; its broad
criteria and the NOT_RUN boundaries above are not discharged by these checks.
