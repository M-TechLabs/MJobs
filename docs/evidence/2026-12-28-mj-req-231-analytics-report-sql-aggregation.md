# MJ-REQ-231 / issue #232: profile analytics bounded reads and SQL source aggregation (PARTIAL)

Refs #232. Tested executable source: `4f26f097862993fcd2f4c4b499b15e9b2abcb80d`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`). This record is
documentation only; its commit does not alter executable or verification inputs.
The requirement remains **PARTIAL** and issue #232 stays open.

## Resumed candidate and slice

The preserved unmerged local candidate `1bc8eeb1bc44c7e3bb400ae2e17a067cf0da7b02`
from `MulattoTech/luna-232-bounded-performance` was resumed on the protected base
as `72bf11742` (window-bounded `JOB_DISCOVERED` and application candidate reads,
with the preserved `docs/evidence/2026-12-27-mj-req-231-analytics-window-bound.json`).
On top of that candidate, `4f26f097862993fcd2f4c4b499b15e9b2abcb80d` removes the
remaining unbounded historical posting and posting-value-candidate loads in
`services/analytics/report.py`:

- Source and company-source attribution is aggregated in SQL over distinct
  jobs per source, with dialect-safe JSON string type checks, bounded job-id and
  application-job-id batches, and malformed source metadata excluded exactly.
- Salary-distribution job attribute rows are streamed (`yield_per=500`) instead
  of materialized as one Python list.
- `GET /profiles/{profile_id}/analytics` keeps its existing response shape and
  values; source effectiveness, company-source effectiveness, source-attribution
  coverage, average match, application rates and salary distribution semantics
  are preserved.

## Failing regression before the fix

New test:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_aggregates_posting_attribution_without_fetching_every_posting`

Before `4f26f0978`, the test failed with:

```text
AssertionError: 'count(distinct' not found in 'select job_postings.id, job_postings.job_id
from job_postings
where job_postings.job_id in (?, ?, ?, ?)'
```

After the fix the test passes and asserts that every SQL statement touching
`job_postings` or `posting_value_candidates` aggregates with `count(distinct(...))`,
plus exact source/company attribution, coverage, duplicate-observation
deduplication, jobs-without-applications denominators and malformed JSON metadata
exclusion.

## Exact local checks

Workspace interpreter was prepared with the protected
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree ... -ExpectedHead c12568c...`
(Python 3.12.10 isolated venv, `pip check` clean).

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `11 passed, 4 subtests passed in 11.67s` (new test fails before fix, passes after).
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `45 passed, 64 subtests passed in 61.49s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py`
  -> `5 passed in 69.54s`.
- `.venv/Scripts/python.exe -m tools.verification.catalogue`, `progress validate`,
  `progress_dashboard --check`, `commit_provenance --commit HEAD` and `HEAD~1`,
  `py_compile`, `git diff --check` -> all PASS.

## Guarded synthetic PostgreSQL scale witness

Named lease: `slot-2`, owner DeepSeek Harness worker `task_8c0d4459577a`
(dispatch `ctx_f0a5548ca8b7`), exact head `4f26f097862993fcd2f4c4b499b15e9b2abcb80d`,
admission CPU below 70%, free RAM above 12 GiB, committed below 90%.
Each run used one disposable loopback PostgreSQL container via
`.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 --max-fixtures 1 -- ...`
(pinned local `postgres:17` digest, 512 MiB memory, 1 CPU, 256 pids, private random
schema, disposed after run). No Redis, full-stack Compose, browser, production
data, external provider or submission was used.

Targeted PostgreSQL integration test command (exact head):

```text
.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 --max-fixtures 1 -- .venv/Scripts/python.exe -m pytest -q -s -p no:cacheprovider tests/integration/test_company_source_view_scale_232_postgres.py::CompanySourceViewScalePostgreSQLTests::test_stated_scale_volumes_paginate_bounded_on_postgresql
```

Result: `1 passed in 17.98s` (PostgreSQL; fixture disposed as
`mjobs-fixture-9002e3d342e8`). Seed counts: 100 companies, 100 sources, 10,000
canonical jobs, 100,000 postings, 2,000 applications, 100,000 snapshots,
100,007 posting-value candidates (including seven malformed metadata rows) and
10,000 `JOB_DISCOVERED` audit events. Analytics observations from the test:

```json
{"analytics": {"status": 200, "elapsed_s": 3.5818, "attribution_query_count": 6, "max_attribution_rows": 100, "jobs_total": 10000, "applications_total": 2000, "source_rows": 100, "company_source_rows": 100}, "counts": {"companies": 100, "jobs": 10000, "postings": 100000, "applications": 2000, "sources": 100, "candidates": 100007}}
```

The test asserts every attribution query touching `job_postings` or
`posting_value_candidates` is aggregate and returns at most 100 rows, while all
100 source and 100 company-source rows report 100 jobs and 20 jobs with
applications (20.0% rate) and coverage is 10,000 attributed / 0 unattributed jobs.

Baseline comparison against the resumed candidate `72bf11742` on a separate
fresh schema with the same seeded volumes: the old Python implementation fails
on PostgreSQL with `psycopg.OperationalError: sending query and params failed:
number of parameters must be between 0 and 65535` while binding 100,000 posting
IDs in its candidate lookup; the new implementation passed the targeted PostgreSQL test above with 6 aggregate attribution queries returning at most 100 rows and matching all expected totals on the same seeded volumes.

Local raw logs (not hosted CI):
- `H:/DEV/MJobs-campaign/handoffs/issue232-analytics-pg-test-r1-20261228.log`
  (SHA-256 `e46cbb1129cc6c6d42f5a69bf969c8c3583727f025021fb28d266937601b97ba`)
- `H:/DEV/MJobs-campaign/handoffs/issue232-analytics-measure-baseline-20261228.log`
  (SHA-256 `ba42a6588a6a02a499e318ebe5c3f697a39643980f4dd4895d129725e9d84b48`)

## Remaining gates and limitations

- MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice and
  does not modify canonical acceptance matrices or planning records.
- Remaining MJ-REQ-231 criteria not proven here: other application modes, deep
  pagination, sustained browser/total process memory, sustained or concurrent
  latency, and other posting-consuming views (see
  `docs/evidence/2026-12-28-mj-req-231-scale-evidence.md`).
- Timings are single local disposable-container observations, not an SLA or
  benchmark; hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek
  first-pass review, independent non-author exact-head GO, unresolved-thread,
  queue/merge and owner decisions remain pending.
- The merged #2321 diagnostic guard, #5 persistence pool, production data,
  settings, secrets, external providers and submissions were untouched.

