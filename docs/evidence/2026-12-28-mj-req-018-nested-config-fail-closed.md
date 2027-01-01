# MJ-REQ-018 (#19): deeply nested browser fallback configuration fail-closed correction

Date: 2026-12-28 UTC. Requirement: issue #19 / MJ-REQ-018.
Existing canonical PR: #2371 on branch `MulattoTech/dsh-0505-19-finish`.

## Exact objects

- Starting candidate head: `815a676b6a3a03142b6c75244e5918802b96feaa`
  (existing PR #2371 head; all prior candidate commits preserved).
- Protected live `main` checked before edits and again before publication:
  `fd49c00a234553d2323cedbd53c5517cadf2f7a0` (it advanced from
  `8cdb6f40857610f7ea06def7b647aec585210f02` via PR #2365, whose delta touched
  only `.github/workflows/`, `docs/`, `tests/ci/`, `tests/unit/` CI tests and
  `tools/ci/`).
  The main delta since candidate base `c556cfebc14ad62e61aab27ef839063f17a1f5f4`
  remains disjoint from `services/discovery/sources/strategy_decision.py`,
  `services/company_discovery/flywheel.py` and the #19 tests. A read-only
  `git merge-tree --write-tree HEAD origin/main` check produced tree
  `bbedf10299d542a05ce94bb74b62a12033c0a090` with no conflicts; the branch was
  not rebased or force-pushed.
- New source/test commit: `8582418b42f19e70074c64b1e98a365141a6736e`
  (tree `31b11034358921f013fc62b432927e519efbd5ae`).
- This evidence document and the task handoff JSON are the docs-only follow-up
  on the same branch and existing PR.

## Confirmed prior selector corrections remain green

The three selector corrections from existing PR #2371 were re-verified first in
the lock-matched workspace interpreter:

1. Contradictory `available: true` browser-fallback payloads with a
   non-configured reason fail closed.
2. Duplicate tenant keys in `MJOBS_BROWSER_COLLECTION_ORIGINS` fail closed as
   `BROWSER_CONFIGURATION_INVALID`.
3. Configured browser fallback (rung 6) outranks an explicit accessibility-only
   candidate (rung 7) when no structured endpoint exists, while an explicit
   browser candidate still wins the rung-6 tie.

## Concrete remaining gap found with failing regression

`configured_browser_fallback` parses `MJOBS_BROWSER_COLLECTION_ORIGINS` with
`json.loads`. A deeply nested JSON value that is still within the existing
8192-byte configuration bound raises `RecursionError` from the decoder instead
of returning the documented fail-closed `BROWSER_CONFIGURATION_INVALID` result.
The exception escaped the selector decision boundary rather than failing
closed.

Failing regression before the fix:

```text
tests/unit/test_mj_req_018_strategy_decision.py::test_deeply_nested_browser_configuration_fails_closed
RecursionError: maximum recursion depth exceeded while decoding a JSON array from a unicode string
at services/discovery/sources/strategy_decision.py:241
1 failed, 60 deselected
```

## Correction delivered in `8582418b4`

- `services/discovery/sources/strategy_decision.py`: catch `RecursionError` at
  the configuration decode boundary so deeply nested configuration fails closed
  with `BROWSER_CONFIGURATION_INVALID` and never echoes configured values.
- `tests/unit/test_mj_req_018_strategy_decision.py`: add the bounded nested
  array regression proving the fail-closed result.

## Verification on exact source tree `8582418b4` (`31b110343`)

Interpreter prepared by the protected handoff script with `-Worktree` and
`-ExpectedHead` for this workspace; lock-matched isolated Python 3.12.10 with
`pip check`: `No broken requirements found.`

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  tests/integration/test_mj_req_018_structured_first_browser_decision.py
  --tb=short
```

Result: **67 passed** in 3.59s, zero failed/skipped.

Affected lock-matched 20-file suite (same list as
`docs/evidence/2026-12-28-mj-req-018-structured-first-browser-decision.md`):
**394 passed, 184 subtests passed** in 145.37s, zero failed/skipped.

Adjacent six-file suite: **46 passed, 4 skipped** (PostgreSQL-gated cases
require `MJOBS_TEST_POSTGRES_URL`; not counted as passed), 2 subtests passed
in 49.31s.

`tests/integration/test_ats_migration_retention.py -k ambiguous -q`:
**1 passed**, 4 deselected in 4.25s.

Repository gates run on the exact source tree:

- `python -m tools.verification.commit_provenance --commit 8582418b4`: PASS
  (provenance complete for 2 source files).
- `python -m tools.verification.catalogue`: PASS.
- `python -m tools.verification.progress validate`: PASS.
- `python -m tools.verification.progress_dashboard --check`: CURRENT.
- `python -m tools.ci.check_repository`: PASS (0 errors).
- `python -m tools.ownership_index --check`: current.
- `git diff --check`: PASS.
- Resource gate before tests: FreePhysGiB 25.19 (>= 8), CommitPct 72.5
  (<= 90). After tests: FreePhysGiB 24.43, CommitPct 79. No heavy fixtures,
  containers, live providers or browser processes were used.

## Overlap, holds and remaining gates

- Open PRs #2287 and #2319 also touch `services/company_discovery/flywheel.py`;
  this follow-up does not edit `flywheel.py`. `strategy_decision.py` and the
  focused tests are touched only by PR #2371, and no open PR touches
  `services/discovery/sources/browser.py` or `contract.py`.
- No edits to #132 OCR runtime, browser runtime/provider access, shared
  adapters, held discovery files or canonical planning acceptance records.
  No live provider/site call, browser/Playwright launch, OCR runtime,
  PostgreSQL/Redis/WSL/Docker fixture, full suite, nested worker, external
  submission, settings, production operation, queue, manual rerun or audit
  action was used.
- Because this worker authored `8582418b4`, which changes candidate bytes, a
  separate independent non-author exact-head review GO is required on the
  final docs-only branch head before any GO or merge.
- Hosted `CI / required` and PR CI secret scan on the new head are the required
  hosted checks; no manual rerun, audit or queue action is performed. Any
  in-progress or pending status is recorded in the PR/handoff without polling.
- Issue #19 / MJ-REQ-018 remains **OPEN/PARTIAL**; PR #2371 uses `Refs #19`
  only, not `Closes`. Remaining acceptance gaps include #132 OCR runtime
  evidence, live browser/DOM ladder acceptance, broader provider coverage and
  owner/Lead canonical acceptance reconciliation.
