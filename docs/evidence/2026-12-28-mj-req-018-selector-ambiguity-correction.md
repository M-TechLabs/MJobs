# MJ-REQ-018 (#19): selector precedence and browser-fallback ambiguity correction

Date: 2026-12-28 UTC. Requirement: issue #19 / MJ-REQ-018.
Existing canonical PR: #2371 on branch `MulattoTech/dsh-0505-19-finish`.

## Exact objects

- Starting candidate head: `f306b6e1cd0ccb97a8820bdcd17ea9309d8070f8`
  (existing PR #2371 head; all existing candidate commits preserved).
- Protected live `main` checked before edits and again before publication:
  `8cdb6f40857610f7ea06def7b647aec585210f02`.
  The main delta since candidate base `c556cfebc14ad62e61aab27ef839063f17a1f5f4`
  is disjoint from `services/discovery/sources/strategy_decision.py`,
  `services/company_discovery/flywheel.py` and the #19 tests. A read-only
  `git merge-tree --write-tree HEAD origin/main` check produced tree
  `e37f6558e637763cc2515604fefbc83f5dd287ca` with no conflicts; the branch was
  not rebased or force-pushed.
- New source/test commit: `067f4b27e52dbc81e7546f9028e5c284a76291ca`
  (tree `1b20a68f530b1060cad0feccafaaa1c73ded3499`).
- This evidence document and the task handoff JSON are the docs-only follow-up.

## Concrete remaining gaps found with failing regressions

1. `decide_source_collection` accepted a contradictory browser-fallback mapping
   with `available: true` but a non-configured reason (for example
   `BROWSER_ORIGIN_AMBIGUOUS`, `BROWSER_ORIGIN_UNCONFIGURED`,
   `BROWSER_ORIGIN_INVALID`, `BROWSER_CONFIGURATION_INVALID`,
   `BROWSER_FALLBACK_UNAVAILABLE`, a missing reason, or an unknown reason) and
   treated it as an available configured fallback, selecting browser rendering.
2. `configured_browser_fallback` accepted duplicate tenant keys in
   `MJOBS_BROWSER_COLLECTION_ORIGINS`. `json.loads` silently kept the last
   duplicate value, so a configuration that declared the same tenant for two
   different origins could select browser fallback for the last origin instead
   of failing closed as ambiguous configuration.
3. With no structured endpoint, an explicit `ACCESSIBILITY`-only candidate
   (rung 7) outranked an available configured browser fallback (rung 6), which
   inverted the documented browser-rendering-before-accessibility order.

Before the fix, the focused suite had **10 failed, 56 passed**: the
contradictory-reason cases, the duplicate-key unit and loopback integration
cases, and the browser-fallback-versus-accessibility case all failed.

## Correction delivered in `067f4b27e`

- `services/discovery/sources/strategy_decision.py`:
  - browser-fallback normalization now rejects any `available: true` value whose
    reason is not exactly `BROWSER_ORIGIN_CONFIGURED`; known safety reasons are
    reported as unavailable and missing/unknown reasons become
    `BROWSER_FALLBACK_UNAVAILABLE`;
  - `MJOBS_BROWSER_COLLECTION_ORIGINS` is parsed with a duplicate-key-rejecting
    object hook, returning `BROWSER_CONFIGURATION_INVALID` for duplicate tenant
    keys;
  - without structured candidates, an available configured browser fallback is
    selected ahead of an explicit accessibility-only candidate, while an
    explicit browser candidate still wins the rung-6 tie.
- `tests/unit/test_mj_req_018_strategy_decision.py` and
  `tests/integration/test_mj_req_018_structured_first_browser_decision.py` add
  the failing regressions and retain synthetic loopback/fake-source and
  fail-closed browser-construction guards only.

## Verification on exact source tree `067f4b27e` (`1b20a68f5`)

Interpreter prepared by the protected handoff script with `-Worktree` and
`-ExpectedHead` for this workspace; lock-matched isolated Python 3.12.10 with
`pip check`: `No broken requirements found.`

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  tests/integration/test_mj_req_018_structured_first_browser_decision.py
  --tb=short
```

Result: **66 passed** in 3.84s, zero failed/skipped (rerun after the commit).

Affected lock-matched 20-file suite (same list as
`docs/evidence/2026-12-28-mj-req-018-structured-first-browser-decision.md`):
**393 passed, 184 subtests passed** in 149.54s, zero failed/skipped.

Adjacent six-file suite: **46 passed, 4 skipped** (PostgreSQL-gated cases
require `MJOBS_TEST_POSTGRES_URL`; not counted as passed), 2 subtests passed
in 53.47s.

`tests/integration/test_ats_migration_retention.py -k ambiguous -q`:
**1 passed**, 4 deselected in 6.25s.

Repository gates run on the resulting tree:

- `python -m tools.verification.commit_provenance --commit 067f4b27e`: PASS
  (provenance complete for 3 source files).
- `python -m tools.verification.catalogue`: PASS.
- `python -m tools.verification.progress validate`: PASS.
- `python -m tools.verification.progress_dashboard --check`: CURRENT.
- `python -m tools.ci.check_repository`: PASS (0 errors).
- `python -m tools.ownership_index --check`: current.
- `git diff --check`: PASS.
- Resource gate before tests: FreePhysGiB 24.77 (>= 8), CommitPct 60.7
  (<= 90). No heavy fixtures, containers, live providers or browser processes
  were used.

## Overlap, holds and remaining gates

- Open PRs #2287 and #2319 also touch `services/company_discovery/flywheel.py`;
  this follow-up does not edit `flywheel.py`, `strategy_decision.py` is touched
  only by this PR, and the new tests are unique to this PR. No repository hold
  blocked these two narrow selector/test files.
- No edits to #132 OCR runtime or #71 shared adapters; no live/browser provider
  evidence, real Chromium, OCR runtime, PostgreSQL/Redis/Docker fixture, full
  suite, scan, queue, settings or paid feature was used.
- Hosted `CI / required`, PR CI secret scan (the required scan; no manual rerun
  or audit), independent non-author exact-head GO on the final docs-only head,
  merge queue and owner acceptance reconciliation remain with Lead.
  This follow-up alters candidate bytes, so another independent non-author
  exact-head review is required before any GO or merge.
- Issue #19 / MJ-REQ-018 remains **OPEN/PARTIAL**; PR #2371 uses `Refs #19`
  only, not `Closes`. Issue #132 OCR remains independent and blocked.
