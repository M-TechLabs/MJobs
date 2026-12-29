# Issue #460 campaign analytics response-guard semantic reconciliation

Status: PARTIAL; Refs #460 (MJ-REF-049). Issue #460 remains OPEN. This is
task `task_e3adcb7fab30` / dispatch `ctx_10e0e0cb9c1e` on branch
`reconcile-2343-460` in worktree `H:\DEV\Orca\workspaces\MJobs\dsh-0210-2343`.

## Start state, ownership and preserved work

- Preflight verified a clean worktree at
  `00674963da0844e44b41b35591eafe6e3dc4f63c`, whose parent merge
  `338a44034` contains protected main
  `c90cb6d0a014fa2e704ddd369671bdc349fe8265` and prior draft head
  `f733795e52ea2ef0149ab690c60f68499a63c4ac` with all fourteen inherited
  commits preserved. Remote draft PR #2343
  (`MulattoTech/sweep-1300-460`) was still at `f733795e...`.
- Prior dispatch `ctx_40d49e52916c` is stopped/exited/released; current
  dispatch `ctx_10e0e0cb9c1e` is the sole live owner for this worktree.
  `planning/CLAIMS.json` has no standing claims. Open-PR inventory checked
  read-only: PR #2360 owns `workers/dispatch.py`, `docs/evidence/` and
  discovery tests that do not overlap this slice; ownership remains distinct.
- No held path was modified by this dispatch. Held PR #2314 paths
  (`apps/web/src/campaign-analytics.test.tsx`, `apps/web/src/campaign-analytics.tsx`,
  `docs/CAMPAIGN_ANALYTICS_LINEAGE.md`, `services/discovery/campaign_analytics.py`,
  `tests/browser/test_campaign_analytics_local_only_460.py`,
  `tests/integration/test_campaign_analytics_api.py`,
  `tests/integration/test_campaign_analytics_funnel.py`), held #459/#2337
  paths, held PR #1964/#2299 paths, PR #2360 paths and notification paths
  were left untouched. The inherited branch still carries the earlier
  `apps/web/src/campaign-analytics.tsx` delta from `f733795e5`; this dispatch
  did not alter it. Merge-order overlap with held #2314/#1964 remains flagged
  for the integration owner.
- No pushes, scans, ready marks, queueing, explicit workflow runs, external
  submissions, settings/secrets/rules/paid-feature changes, force pushes,
  desktop windows/dialogs, full suites, heavy fixtures or nested workers. No
  file from `C:\Tools\Diagnostics` or other old evidence folders was opened
  or run.

## First unmet locally testable criterion and reproduction

- Criterion: the mounted response guard must fail closed on semantically
  contradictory attribution, drill-through, historical-configuration and
  time-series payloads, not merely malformed field types. Previously a
  patched service response containing contradicted lineage, overlapping
  unknown outcomes, wrong stage kinds, unknown attributions, malformed
  configuration versions, complete-looking discovered totals with missing
  run counts, duplicate groups or non-causal limitations was returned as
  HTTP 200.
- Regression added to
  `tests/integration/test_analytics_campaign_mounted_attribution_460.py`
  (`test_mounted_response_guard_rejects_semantic_attribution_conflicts`)
  first failed on the pre-fix tree: 9 semantic mutation subcases returned
  200 instead of 500 `CAMPAIGN_ANALYTICS_RESPONSE_INVALID`.
- Source path: `apps/api/campaign_analytics.py`. Test path:
  `tests/integration/test_analytics_campaign_mounted_attribution_460.py`.

## Implemented fix and commits

- `2d34a4f7ad21716fd83c2f6da034b24a29d25f01` — response guard now rejects:
  application/outcome-unknown lineage inconsistent with attributed or
  unattributed groups; unknown outcome ids duplicating/overlapping known
  outcome events; duplicate application ids and non-exact unknown-outcome
  sets when not truncated; event kinds outside their durable stage contract;
  attributions outside `USER_REPORTED`/`EXTERNAL_USER_REPORTED`/
  `USER_REPORTED_EMAIL`; configuration versions outside the sha256 contract;
  duplicate campaign/source groups; day-level discovered-total and daily
  series inconsistencies; attributed `DISCOVERY_ONLY` groups with raw
  application events; and empty/non-causal limitations.
- `9bbd25d8e57bc072e12de19fa81e2654178b83bc` — historical configuration
  snapshots in the response now require their campaign id, non-empty name,
  criteria mapping, unique non-empty source ids and updated timestamp.
- Exact tested source commit and tree:
  `9bbd25d8e57bc072e12de19fa81e2654178b83bc` (tree
  `9f75d4029e5c0f61808181700ea91795e964c693`), parent
  `2d34a4f7ad21716fd83c2f6da034b24a29d25f01`. This handoff is a docs-only
  child commit; no source/test changes follow the tested commit.

## Executed checks on the exact tested source commit

- Python prepared via
  `H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree <worktree> -ExpectedHead 00674963da0844e44b41b35591eafe6e3dc4f63c`
  -> isolated locked Python 3.12.10 at worktree `.venv`; `pip check` PASS.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_analytics_campaign_query_contract_460.py tests/integration/test_analytics_campaign_mounted_attribution_460.py tests/integration/test_campaign_analytics_api.py tests/integration/test_campaign_analytics_funnel.py tests/integration/test_campaign_analytics_worker_460.py tests/unit/test_analytics_report.py tests/integration/test_source_attribution_analytics.py --tb=short`
  -> 42 passed, 52 subtests passed in 38.23s.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/browser/test_campaign_analytics_connected_460.py tests/browser/test_campaign_analytics_mounted_attribution_460.py tests/browser/test_campaign_analytics_worker_460.py --tb=short`
  -> 4 passed in 27.20s (headless Chromium, loopback synthetic SQLite).
- `npm --prefix apps/web test -- src/campaign-analytics.test.tsx src/campaign-analytics-dashboard-provenance.test.tsx src/campaign-analytics-metrics-readback.test.tsx src/campaign-analytics-version-readback.test.tsx src/campaign-analytics-window-provenance.test.tsx`
  -> 5 files / 38 tests passed.
- `npm --prefix apps/web run typecheck` -> exit 0;
  `npm --prefix apps/web run build` -> PASS (Vite large-chunk advisory only).
- `py_compile` on both changed Python files PASS; `git diff --check
  c90cb6d0a..HEAD` PASS; `commit_provenance` PASS on both source commits;
  worktree clean at tested head. Host observed 28.79 GiB physical free /
  47.53% committed, H: 524.57 GiB free (85.92% used), C: 184.17 GiB free
  (89.01% used).

## Per-acceptance-criterion evidence and remaining gates

- Criterion 1 (discovered jobs, qualified matches, applications, responses,
  interviews and outcomes by campaign/source/profile/time): synthetic mounted
  funnel/window/profile tests plus guard rejection of duplicate groups and
  inconsistent daily/discovered totals passed on exact head. Local synthetic
  fixture proven; PostgreSQL/Redis and live/native data NOT_RUN.
- Criterion 2 (durable deduplicated event attribution with explicit
  denominators, sample sizes and unknown/missing outcomes): persistence
  reopen readback, duplicate dedupe and sample-size assertions plus guard
  rejection of lineage mismatches, unknown/known overlap, stage-kind/attribution
  violations and malformed configuration versions passed on exact head.
  PostgreSQL/Redis remains NOT_RUN.
- Criterion 3 (observational limits, historical configuration, never causal):
  mounted limitations/causal disclosure, preserved historical configuration
  tests and guard enforcement for limitations and configuration snapshots
  passed on exact head. Browser rendering proof passed with synthetic SQLite;
  native runtime/live evidence remains NOT_RUN.
- Issue #460 stays OPEN/PARTIAL with `Refs` only: prerequisite #459 /
  MJ-REF-048 remains OPEN/PARTIAL, held PR #2314 target/local-only work is
  outstanding, no acceptance matrix promotion was made, and broader campaign
  lineage/native/PostgreSQL evidence is incomplete.
- Remaining gates handed to Lead on exact publication head (this docs child):
  fresh independent non-author exact-head review; unspent one-use Docker
  gitleaks v8.30.1 scan on a fresh temporary clone (NO SCAN GRANT, not run);
  publication approval and push of the exact head to PR #2343 draft;
  fresh hosted `CI / required` on that exact head (remote `f733795e` checks
  are stale); fresh runner conditions; PostgreSQL/Redis/full-suite heavy
  fixtures pending lane and host floors; owner decision on held PR
  #2314/#1964 overlap and merge order. Named holds (#2314, #1964, #2299,
  #459/#2337, #391, notification paths) remain preserved.
