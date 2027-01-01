# MJ-REF-050 / issue #461 — daily review inbox material-revision and decision-replay readback

Result: **PARTIAL**. Issue #461 remains OPEN and the PR uses `Refs #461` only.
No issue closure, canonical acceptance-matrix promotion, queue action or merge
decision is claimed.

## Base, candidate and scope

- Live protected main checked from canonical GitHub and fetched:
  `8cdb6f40857610f7ea06def7b647aec585210f02` (contains the dispatch base
  `c12568c809948de3e22c791e58b0e5cd004dda6f`). Main changes since PR base
  `c556cfebc14ad62e61aab27ef839063f17a1f5f4` touch no daily-review-inbox owned
  path; PR #2344 remained `OPEN`, ready, `MERGEABLE`/`CLEAN` before edits.
- Exact starting candidate and remote PR head:
  `00315f1827eb02d3ecc5ba7098f94ba4a35c8f28` on
  `MulattoTech/sweep-1250-461` (base `c556cfebc14ad62e61aab27ef839063f17a1f5f4`).
- Tested source/test commit:
  `8f4bae0ee26be9e793c6b3d7cacd9f252ec71e26` (tree
  `a6f5ab0809d4c1cdc8b3104f792ae761cd8c0afc`), a non-force descendant of
  `00315f182`. All existing candidate bytes are preserved; this update changes
  only owned daily inbox backend/test files:
  `apps/api/daily_review_inbox_routes.py` and
  `tests/integration/test_daily_review_inbox_routes_461.py`.
- Open PR overlap check: only PR #2344 lists daily-review-inbox files among open
  PRs; held #2299 UI/CSS/unit test, #1964 form-route path, #2287 and #2257
  (now merged on main) were not edited.

## Concrete gaps and failing-regression proof

Both gaps were reproduced with failing regressions before the fix on the
starting candidate `00315f182`:

1. **Later invalid in-window revision masked an earlier valid material change.**
   `_material_change_times` selected the highest `(occurred UTC, sequence)`
   in-window revision and only then validated its exact revision id, material
   hash and predecessor. A later in-window row that was itself not a valid
   material change (same material hash as its predecessor, mismatched revision
   id, or invalid material hash) therefore suppressed an earlier valid
   in-window material-change revision.
   Pre-fix command:
   `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider "tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_later_invalid_revision_does_not_mask_earlier_valid_material_change"`
   -> **1 failed**: only the control job was reported; `mask-nonmaterial`,
   `mask-wrong-id` and `mask-bad-hash` were missing.
   Fix: page candidates over `(job_id, sequence)`, keep in-window rows whose
   revision id and material hash are valid, fetch predecessors in bounded
   chunks, and validate candidates in descending `(occurred UTC, sequence)`
   order until the first valid material change with a verified predecessor.
2. **Durable decision replay returned 404 when the job left the bounded scan.**
   `daily_review_decision` checked current candidate/selection eligibility before
   checking whether the request id was already durably recorded. A network retry
   of an already-saved REVIEWED/SNOOZED request therefore returned
   `404 DAILY_REVIEW_JOB_NOT_ELIGIBLE` after the canonical job's current match
   dropped out of the bounded candidate scan, instead of reading back the
   stored decision.
   Pre-fix command:
   `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider "tests/integration/test_daily_review_inbox_routes_461.py::DailyReviewInboxRouteTests::test_replay_reads_back_durable_decision_when_job_leaves_candidate_scan"`
   -> **1 failed**: `404 != 200` with body
   `{"detail":{"code":"DAILY_REVIEW_JOB_NOT_ELIGIBLE"}}`.
   Fix: resolve the idempotent replay marker before eligibility/selection checks;
   an existing request reads back its durable decision (content conflicts still
   return `409 DAILY_REVIEW_REQUEST_CONFLICT` inside the write helper), while new
   decisions still require current eligibility and selection.

## Executed checks at exact tested commit 8f4bae0ee

- Environment: protected `prepare-worker-python.ps1 -Worktree ... -ExpectedHead
  8f4bae0ee26be9e793c6b3d7cacd9f252ec71e26 -CheckOnly` -> PASS
  (isolated Python 3.12.10, `No broken requirements found.`); web
  `package-lock.json` SHA-256
  `9c0a91da46b380487e7341c33ac98eb7f783167cd12700936f9ed9b37beafa6c`.
- Focused Python (SQLite):
  `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_daily_review_inbox.py tests/unit/test_daily_review_inbox_future_cutoff_461.py tests/unit/test_daily_review_overflow_461.py tests/integration/test_daily_review_inbox_routes_461.py tests/integration/test_daily_review_inbox_future_cutoff_461.py tests/integration/test_daily_review_inbox_window_bounds_461.py tests/integration/test_daily_review_inbox_digest_reopen_461.py tests/integration/test_daily_review_inbox_process_restart_461.py`
  -> **57 passed, 4 subtests passed**.
- Focused web:
  `npm --prefix apps/web test -- src/daily-review-inbox-mounted-461.test.tsx src/daily-review-inbox-interactions-461.test.tsx src/daily-review-inbox-readback-461.test.tsx src/daily-review-inbox-digest-461.test.tsx src/daily-review-inbox-connected.test.tsx src/daily-review-inbox.test.tsx src/review-queue-ledger.test.tsx`
  -> **7 files, 72 passed**.
- Web lint/typecheck/build (`apps/web`): focused ESLint 9 files -> exit 0;
  `tsc --noEmit` -> exit 0; `vite build` -> exit 0 (assets
  `index-CQcYaQye.css`, `index-CFzIVl7F.js`; existing large-chunk advisory only).
- Guarded PostgreSQL 17 at exact head, claimed named slot-2 with >12 GiB free
  RAM and <90% commit, isolated loopback disposable container pinned to
  `sha256:d74eeac9a635390a49bc21bd49fccd973de707e2a53a76ac49b552b8712ec46f`:
  `.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --max-fixtures 2 --ttl-minutes 15 -- .venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_daily_review_inbox_postgres_461.py`
  -> **4 passed**; container `mjobs-fixture-791531769281` disposed; slot-2
  released `guard_exit=0`.
- Mounted headless Chromium at exact head on fresh build, claimed named slot-3
  lease and released: `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider
  tests/browser/test_daily_review_inbox_connected_461.py
  tests/browser/test_daily_review_inbox_interactions_461.py`
  -> **5 passed, 6 subtests passed**; loopback-only synthetic SQLite, no
  containers or external requests; slot-3 released `test_exit=0`.
- Repository validators: `.venv/Scripts/python.exe -m tools.verification.catalogue`
  -> PASS; `progress validate` -> PASS; `progress_dashboard --check` ->
  CURRENT; `git diff --check` clean;
  `commit_provenance --commit 8f4bae0ee` -> PASS (2 source files).

## Per-criterion evidence and remaining gates

1. Bounded daily batch with explicit cutoff/timezone: existing unit, route,
   PostgreSQL, web-module and mounted browser coverage plus the new
   latest-valid-material-revision regression at exact head.
2. Canonical dedupe and retained reviewed/snoozed decisions across retries and
   restart: existing unit/route/digest-reopen/process-restart/PostgreSQL/browser
   coverage plus the new durable-replay-after-scan-departure regression at exact
   head.
3. Rationale, source/date evidence, unknowns and no submission: unchanged
   existing web/mounted/browser coverage at exact head; no application or
   operation state was written by any inbox check.

Remaining gates handed to Lead:

- Fresh independent non-author exact-head GO on
  `8f4bae0ee26be9e793c6b3d7cacd9f252ec71e26`; prior reviews/scans bind older
  heads only.
- Normal PR CI secret scan, security/dependency, hosted required checks on the
  new pushed head (no local scan, manual rerun, audit label or queue action).
- Issue #461 remains PARTIAL because required queue foundations remain
  incomplete (MJ-PR-031/032/051/053 QUEUED, MJ-PR-055 IN_PROGRESS;
  MJ-PR-148/149 MERGED) and owner acceptance is separate.
- Unmerged scheduled digest lineage and shared discovery/scheduler wiring remain
  out of scope; held #2299 UI and other owners' paths untouched.
- Full local suite, deployed runtime, Redis, real notifications/providers,
  scheduled email/send and deployed OS service restart remain NOT_RUN; the
  restart proof remains a synthetic two-process SQLite fixture.
