# Issue #460 mounted campaign analytics filter and attribution verification

Status: PARTIAL; Refs #460 (MJ-REF-049). Issue #460 remains OPEN. This is
task `task_3aba53258ff9` / dispatch `ctx_48506a170e91` on branch
`MulattoTech/sweep-1300-460`.

## Starting point, protected main and hold boundaries

- Resumed exact existing checkout at
  `cb13d1f2b11b6e6f3af4b88ed6d431c6a140da48` with exact prior source
  `4b2aa39a60ec180a8e073c964e0ecf75f8a81387` and its verified tests intact.
- Held paths were not modified: PR #2314's seven campaign analytics paths
  (`apps/web/src/campaign-analytics.test.tsx`,
  `apps/web/src/campaign-analytics.tsx`, `docs/CAMPAIGN_ANALYTICS_LINEAGE.md`,
  `services/discovery/campaign_analytics.py`,
  `tests/browser/test_campaign_analytics_local_only_460.py`,
  `tests/integration/test_campaign_analytics_api.py`,
  `tests/integration/test_campaign_analytics_funnel.py`), held #459/#2337
  discovery paths, and PR #1964/#2299 shared analytics UI/main.py paths
  (`apps/api/main.py`, `apps/web/src/analytics.tsx`,
  `apps/web/src/source-attribution-analytics.tsx`, and their existing tests)
  were left unchanged.
- Only `apps/api/campaign_analytics.py`, new
  `tests/integration/test_analytics_campaign_mounted_attribution_460.py`, and
  this handoff record were added or changed. No remote writes, pushes, PR
  actions, fetches, checkout changes, worktree enumeration, deletions,
  credentials/settings changes, providers, submissions, or desktop launches
  were performed.

## Local implementation

- `apps/api/campaign_analytics.py` retains the fail-closed raw selector
  validation (`start_at`/`end_at` only, single valued, ISO date/time syntax
  before datetime coercion, stable `CAMPAIGN_ANALYTICS_REQUEST_INVALID` and
  `CAMPAIGN_ANALYTICS_WINDOW_INVALID` contracts).
- Added mounted response validation before returning the service payload:
  `CAMPAIGN_ANALYTICS_SCOPE_MISMATCH` (500) rejects another profile id, and
  `CAMPAIGN_ANALYTICS_RESPONSE_INVALID` (500) rejects a non-canonical/other
  requested window, missing/malformed attribution coverage, attribution
  counts/sample sizes/outcomes, or drilldown shapes. Responses remain
  read-only and do not expose rejected payloads or submitted values.
- Added disjoint synthetic SQLite integration coverage through the ordinary
  mounted FastAPI app (`create_app` + `TestClient`) for time-window filtering,
  campaign/source/profile attribution, duplicate match/status/outcome
  deduplication, explicit denominators and unknown outcomes, historical
  configuration retention, drill-through reconciliation, fail-closed
  response/profile scope, and read-only ordinary main.py/analytics routes.

## Exact tested commit and executed checks

- Exact source code/test commit:
  `1f70aa680408d044325e334922d3dde6917e1138` (tree
  `e967d4c6a1fd951ddf615116ae41107825ac43f3`), parent
  `cb13d1f2b11b6e6f3af4b88ed6d431c6a140da48`.
- On that exact commit:
  - `H:/DEV/MJobs/.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_analytics_campaign_query_contract_460.py tests/integration/test_analytics_campaign_mounted_attribution_460.py tests/integration/test_campaign_analytics_api.py tests/integration/test_campaign_analytics_funnel.py tests/integration/test_campaign_analytics_worker_460.py --tb=short`
    -> 28 passed, 31 subtests passed in 37.51s (run observed 14.72 GiB free /
    74.80% committed).
  - `H:/DEV/MJobs/.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_source_attribution_analytics.py --tb=short`
    -> 11 passed, 4 subtests passed in 7.47s (run observed 18.80 GiB free /
    75.82% committed).
  - `py_compile` on both changed Python files -> PASS.
  - `git diff --check` -> exit 0.
  - `python -m tools.verification.commit_provenance --commit 1f70aa680408d044325e334922d3dde6917e1138`
    -> PASS (2 source files, complete trailers).
- Python used the pinned cached runtime `H:/DEV/MJobs/.venv/Scripts/python.exe`
  (fastapi 0.142.1, pydantic 2.13.5, SQLAlchemy 2.1.1, pytest 9.0.3) with no
  installs, network fixture calls, or real providers. All fixtures were
  temporary isolated SQLite databases under `TemporaryDirectory`.

## Per-acceptance-criterion evidence and exact gaps

- Criterion 1 (discovered jobs, qualified matches, applications, responses,
  interviews and outcomes by campaign/source/profile/time): synthetic mounted
  funnel test asserts exact `(campaign_id, source)` groups, per-stage counts,
  inclusive UTC window filtering, open-ended bounds, cross-profile isolation,
  and no other-profile records. **Proven locally for the mounted API/synthetic
  fixture; live data/native runtime remains NOT_RUN.**
- Criterion 2 (durable deduplicated event attribution with explicit
  denominators, sample sizes and unknown/missing outcomes): synthetic mounted
  test asserts duplicate captures/statuses/observed outcomes collapse to one
  earliest event, raw vs deduplicated counts, `sample_sizes`, `outcomes.unknown`
  and `drilldown` reconciliation, plus unattributed MISSING/AMBIGUOUS/INVALID
  lineage. **Proven locally for isolated SQLite fixtures; PostgreSQL/Redis
  remains NOT_RUN.**
- Criterion 3 (observational limits, historical campaign configuration, never
  infer causal effectiveness): mounted response `limitations` states
  observational/non-causal semantics; historical group-specific snapshots are
  retained in-window and through narrow-window fallback; legacy unrelated
  records remain unattributed rather than guessed. **Proven locally; browser
  rendering/Chromium remains NOT_RUN.**
- Issue #460 stays OPEN/PARTIAL because prerequisite #459/MJ-REF-048 remains
  PARTIAL, held PR #2314 target/local-only labeling work remains outstanding,
  and full browser/Chromium, PostgreSQL/Redis, Docker gitleaks or CI secret
  scan (NO SCAN GRANT; pinned image not run), hosted `CI / required`,
  independent non-author review, remote branch push/draft PR, and canonical
  acceptance matrix updates remain NOT_RUN or outside this local-only task
  boundary.
