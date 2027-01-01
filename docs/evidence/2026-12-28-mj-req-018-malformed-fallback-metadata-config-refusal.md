# MJ-REQ-018 (#19): malformed fallback metadata and config refusal correction

Date: 2026-12-28 UTC. Requirement: issue #19 / MJ-REQ-018.
Existing canonical PR: #2371 on branch `MulattoTech/dsh-0505-19-finish`.

## Exact objects

- Starting candidate head: `5fcfc057e4a1317948426de14221d3c2c065dc02`
  (existing PR #2371 head; all prior candidate commits preserved).
- Protected live `main` checked before edits and again before publication:
  `fd49c00a234553d2323cedbd53c5517cadf2f7a0` (unchanged from the prior
  handoff; disjoint from all #19 selector/browser/test paths).
- New source/test commit: `a7e3917df0c7b3f0c2697460dcae68ac96a5c14e`
  (tree `ff709e8904b12a2309a25f9a805407277e2831aa`).
- This evidence document and the task handoff JSON are the docs-only follow-up
  on the same branch and existing PR.

## Existing nested-config and precedence regressions

The nested configuration and precedence regressions from the existing
candidate were run first in the lock-matched workspace interpreter:
**31 passed, 36 deselected** in 4.79s. The prior corrections remain green:
deeply nested browser configuration fails closed, duplicate tenant keys fail
closed, contradictory browser-fallback reasons fail closed, configured browser
fallback outranks accessibility-only candidates, and structured endpoints
outrank browser fallback.

## Concrete remaining gaps found with failing regressions

1. `feed_strategy_candidate` silently ignored malformed feed declaration
   provenance. A partial verification object (missing tier or order, a
   non-integer/bool order, or a non-mapping verification), a non-mapping
   declaration, a non-boolean `endpoint_documentation_verified`, or a verified
   declaration without verification could be accepted through the strategy
   default or caller `fallback_order` instead of failing closed. This could
   silently discard the caller's fallback ordering or default the precedence
   tier.
2. The actual browser/accessibility adapter configuration boundary still
   accepted duplicate tenant keys (last value won), raised `RecursionError`
   instead of `SourceError("BROWSER_CONFIGURATION_INVALID")` for deeply nested
   configuration, and accepted origins containing whitespace/control
   characters because `urlsplit` strips newlines, tabs, carriage returns and
   leading spaces. That disagreed with the selector's deterministic
   fail-closed refusal.

Failing regressions before the fix:

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  -k "malformed_feed_declaration or whitespace_or_control or browser_runtime_refuses"
  --tb=short
```

Result: **18 failed, 61 deselected** in 1.51s. Failures reproduced all eight
malformed feed-declaration/verification cases, all four whitespace/control
origin cases for both requested and configured origins, and duplicate/nested/
whitespace configuration for both `browser` and `accessibility` providers.

## Correction delivered in `a7e3917df`

- `services/discovery/sources/strategy_decision.py`:
  - `feed_strategy_candidate` validates a present declaration as a mapping,
    requires a boolean `endpoint_documentation_verified`, rejects non-mapping
    or partial verification objects, requires verification when documentation
    is verified, and raises fixed `SOURCE_STRATEGY_CANDIDATE_INVALID` instead of
    silently defaulting the tier or ignoring `fallback_order`.
- `services/discovery/sources/browser.py`:
  - `_configured_origin` uses a duplicate-key-rejecting JSON object hook and
    catches `RecursionError`, returning deterministic
    `SourceError("BROWSER_CONFIGURATION_INVALID")`.
  - `_origin` rejects whitespace and control characters before `urlsplit`
    normalization, returning `SourceError("BROWSER_ORIGIN_INVALID")`; the
    selector maps invalid configured origins to
    `BROWSER_CONFIGURATION_INVALID` and invalid requested origins to
    `BROWSER_ORIGIN_INVALID`.
- `tests/unit/test_mj_req_018_strategy_decision.py` adds the 18 regressions
  covering the malformed feed-declaration/verification matrix, whitespace/
  control-character origins, and duplicate/nested/whitespace runtime
  configuration for the browser and accessibility adapters. No browser process,
  Playwright launch, network/provider call or OCR runtime is used.

## Verification on exact source commit `a7e3917df` (`ff709e890`)

Interpreter prepared by the protected handoff script with `-Worktree` and
`-ExpectedHead a7e3917df0c7b3f0c2697460dcae68ac96a5c14e`; lock-matched
isolated Python 3.12.10 with `pip check`: `No broken requirements found.`

Focused suite:

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  tests/integration/test_mj_req_018_structured_first_browser_decision.py
  --tb=short
```

Result: **85 passed** in 3.27s, zero failed/skipped.

Affected lock-matched 23-file suite (the prior 20-file affected list plus the
browser semantic, accessibility DOM and page-crash-retry unit tests affected by
the browser configuration/origin boundary):
**485 passed, 204 subtests passed** in 128.22s, zero failed/skipped.

Adjacent six-file suite:

```text
-m pytest -q -p no:cacheprovider
  tests/integration/test_mj_req_070_endpoint_documentation_readback.py
  tests/integration/test_mj_req_070_unicode_endpoint_readback_71.py
  tests/integration/test_mj_req_070_feed_provenance_lifetime_71.py
  tests/integration/test_monitored_source_strategy_fallback_297.py
  tests/integration/test_monitored_source_replacement_297.py
  tests/integration/test_company_source_view.py
  --tb=short
```

Result: **46 passed, 4 skipped** (PostgreSQL-gated cases require
`MJOBS_TEST_POSTGRES_URL`; not counted as passed), 2 subtests passed in 37.58s.

`tests/integration/test_ats_migration_retention.py -k ambiguous -q`:
**1 passed**, 4 deselected in 2.84s.

Locked web assets (offline locked install, no web source changes):

```text
npm --prefix apps/web ci --offline --ignore-scripts --no-audit --no-fund
npm --prefix apps/web run build
```

Result: **added 238 packages in 3s**; typecheck and Vite production build
passed (`dist/index.html` built), with the existing large-chunk advisory only.
No lockfile or tracked web file changed.

Repository gates run on the source tree:

- `python -m tools.verification.commit_provenance --commit a7e3917df`:
  PASS (provenance complete for 3 source files).
- `python -m tools.verification.catalogue`: PASS.
- `python -m tools.verification.progress validate`: PASS.
- `python -m tools.verification.progress_dashboard --check`: CURRENT.
- `python -m tools.ci.check_repository`: PASS (0 errors).
- `python -m tools.ownership_index --check`: current.
- `git diff --check`: PASS.
- Resource gate before tests: FreePhysGiB 17.58 (>= 8), CommitPct 79
  (<= 90). After tests: FreePhysGiB 22.45, CommitPct 71. No heavy fixtures,
  containers, live providers or browser processes were used.

## Overlap, holds and remaining gates

- Open PRs #2287 and #2319 also touch `services/company_discovery/flywheel.py`;
  this follow-up does not edit `flywheel.py`. `services/discovery/sources/
  strategy_decision.py`, `services/discovery/sources/browser.py` and the #19
  test are touched only by PR #2371 among currently open PRs.
- No edits to #132 OCR runtime, #71 parser/endpoint paths, #57 trigger paths,
  shared held discovery files or canonical planning acceptance records. No
  live provider/site call, browser/Playwright launch, OCR runtime,
  PostgreSQL/Redis/WSL/Docker fixture, full repository suite, nested worker,
  external submission, settings, production operation, queue, manual rerun or
  audit action was used.
- Because this worker authored `a7e3917df`, which changes candidate bytes, a
  separate independent non-author exact-head review GO is required on the
  final docs-only branch head before any GO or merge.
- Hosted `CI / required` and PR CI secret scan on the new head are the required
  hosted checks; no manual rerun, audit or queue action is performed. Any
  in-progress or pending status is recorded in the PR/handoff without polling.
- Issue #19 / MJ-REQ-018 remains **OPEN/PARTIAL**; PR #2371 uses `Refs #19`
  only, not `Closes`. Remaining acceptance gaps include #132 OCR runtime
  evidence, live browser/DOM ladder acceptance, broader provider coverage and
  owner/Lead canonical acceptance reconciliation.
