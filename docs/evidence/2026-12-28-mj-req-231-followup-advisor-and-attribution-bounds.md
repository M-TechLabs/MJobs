# MJ-REQ-231 / issue #232: bounded attribution job windows and advisor report application reads (PARTIAL)

Refs #232. This record is documentation only and does not alter executable or
verification inputs. The executable/test source tested by this record is
`f22eaf379823fb972fc85546bf987528eb44c4b4` (protected live main
`fd49c00a234553d2323cedbd53c5517cadf2f7a0`; earlier PR #2380 executable head
`e7b96414f842d47eccde92f1cc6ea74d5e596379`).
The requirement remains **PARTIAL** and issue #232 stays open.

## New bounded paths

### Profile analytics source attribution windows above SQLite's bind limit

The previous profile report passed every discovered job id into one
`IN (...)` predicate for source attribution. With SQLite's
`MAX_VARIABLE_NUMBER=32766`, a 90-day window containing more than 32,766
discovered jobs failed during SQL compilation/execution with an
`OperationalError` instead of returning the bounded report.

`_bounded_source_attribution` now passes the sorted discovered job ids as one
JSON array bind parameter and joins a dialect-safe table-valued member source
(`json_each` on SQLite, `jsonb_array_elements_text` on PostgreSQL) instead of
an unbounded `IN (...)` list. The existing aggregate, distinct-source count,
attributed-job count, label join, and application-overlap queries remain
single queries with deterministic top-100 ordering, exact totals, labels,
truncation metadata, and coverage counts. An initial 400-id `IN-list` batching
prototype was replaced after the guarded PostgreSQL stated-scale witness
measured 110 attribution queries and 107.9s for the profile report (the prior
baseline on the same fixture was about 4.3s).

### Advisor company report application reads

`advisor_company_report` previously loaded every profile application row in one
unbounded SELECT and retained per-application milestone sets while iterating.
It now streams profile applications in 500-row `id`-keyset batches, resolves
tracking per batch, and accumulates only per-company counters plus each
application's local deduplicated milestone statuses. The returned company
ordering, counts, milestone deduplication, date-window semantics and response
shape are unchanged.

## Failing regressions before fixes

- `tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_source_attribution_handles_more_than_sqlite_bind_limit_jobs`
  passes 33,000 synthetic job ids plus the real fixture job `job-1` to
  `_bounded_source_attribution` against a migrated SQLite store. Against the
  unfixed `36639d53d0ae8b6f1d8700224e37769f31edcbbf` source it failed with
  SQLAlchemy `OperationalError` from the over-limit SQLite variable list; after
  the JSON-array implementation it returns the exact `source-a` row (`jobs` 1,
  `jobs_with_applications` 0, `application_rate` 0.0), `total_sources` 1 and
  `attributed_jobs` 1.
- `tests/integration/test_advisor_company_report_scale_232.py::AdvisorCompanyReportScale232Tests::test_report_batches_application_reads_and_preserves_exact_counts`
  seeds 700 applications across 700 jobs/routes and two companies with
  in-window and out-of-window milestone events, deduplicates repeated INTERVIEW
  events, and checks the exact response plus bounded application SELECTs.
  Against unfixed `36639d53d0ae8b6f1d8700224e37769f31edcbbf` the response
  counts matched but the test failed with `AssertionError: 1 not greater than or
  equal to 2`, because all applications were read by one unbounded SELECT
  without `LIMIT`. After the fix it passes with every application SELECT bounded.

## Exact local checks

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_advisor_company_report_scale_232.py tests/integration/test_advisor_company_report.py tests/integration/test_source_attribution_analytics.py tests/integration/test_dashboard_metrics_api.py tests/integration/test_discovery_analytics_156.py`
  -> `34 passed, 4 subtests passed in 39.64s` on
  `f22eaf379823fb972fc85546bf987528eb44c4b4`.
- `python -m py_compile` on all five changed Python files and
  `git diff --check` -> PASS on `f22eaf379823fb972fc85546bf987528eb44c4b4`.
- Verification validators on `f22eaf379823fb972fc85546bf987528eb44c4b4`:
  `tools.verification.catalogue`,
  `tools.verification.progress validate`,
  `tools.verification.progress_dashboard --check`,
  `tools.ownership_index --check`, `tools.ci.check_repository`,
  `tools.verification.commit_provenance --commit HEAD` -> all PASS.
- Earlier code commit `7208f75948d16c410593a94d15a28a43159c50f2` passed the
  focused checks and validators, and `de61295b4b8701d0743897290f27767f7a0d5436`
  passed the focused checks plus commit provenance and `git diff --check`; their
  evidence is historical after the JSON-array fix.

## Guarded synthetic PostgreSQL witness

Under a fresh owned `slot-1` campaign lease (owner
`DeepSeek Harness worker task_988a8831c14c`, dispatch
`ctx_eb70cd9e34e0`, claimed 2026-12-28T18:22:54Z after CPU/RAM admission,
released `test_exit=0`; disposable container `mjobs-fixture-426825e4819d`
disposed), the guarded fixture ran on exact code head
`f22eaf379823fb972fc85546bf987528eb44c4b4`:

```text
.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 --max-fixtures 1 -- .venv/Scripts/python.exe -m pytest -q -s -p no:cacheprovider tests/integration/test_company_source_view_scale_232_postgres.py::CompanySourceViewScalePostgreSQLTests::test_advisor_company_report_batches_application_reads_on_postgresql tests/integration/test_company_source_view_scale_232_postgres.py::CompanySourceViewScalePostgreSQLTests::test_stated_scale_volumes_paginate_bounded_on_postgresql
```

Result: `2 passed in 35.32s`. Raw log:
`C:/Users/Dylan/AppData/Local/Temp/issue232-followup-pg-20261228.log`
SHA-256 `1D3C2A792BCDFEC38C41C2F2AE687A07127B60DA2A02663318E89ADC11EA50B9`.

- Advisor report PG witness: status 200 in 0.3129s; 1,200 seeded applications
  across two companies produced exact 600/600 application and milestone counts
  with 3 bounded application queries and maximum 500 rows per application
  query; every application query contained `LIMIT`.
- Stated-scale witness: 100 companies, 10,000 jobs, 100,000 postings, 2,000
  applications, 100 sources and 100,007 candidates (seed 10.7752s); jobs page 1
  0.3108s; application-history page 1 0.0465s; profile analytics status 200 in
  7.691s with 8 attribution queries and maximum 100 rows (`jobs_total` 10,000,
  `applications_total` 2,000, 100 source rows and 100 company-source rows);
  source attribution status 200 in 1.8576s with 5,000 stable jobs, candidate
  sample 50,000 of 50,007 truncated and 100 discovery-speed sources.
- Intermediate prototype evidence retained in this session: the 400-id
  `IN-list` batching variant measured 110 attribution queries and 107.9s for
  profile analytics on the same stated-scale fixture, which is why it was
  replaced by the single JSON-array member join (`8` queries, `7.691s` on this
  exact head).

## Criterion accounting and remaining limits

- **Hundreds of thousands of historical postings:** merged scale evidence
  (`docs/evidence/2026-12-28-mj-req-231-scale-evidence.md`) records 250,000
  postings seeded with the higher-volume harness; the guarded PostgreSQL fixture
  records 100,000 postings. Other posting-consuming views, filters, sustained
  runs and production deployment remain unproven.
- **Tens of thousands of canonical jobs:** merged evidence records 25,000 jobs;
  this slice adds a 33,000-job SQLite source-attribution regression and keeps
  the 10,000-job PostgreSQL witness exact. All `/jobs` filters and deep cursors
  are not covered.
- **Thousands of company sources:** merged evidence records 5,000 sources across
  1,000 companies, and `tests/integration/test_company_source_view_scale_232.py`
  plus the guarded PostgreSQL fixture cover bounded first/last pages, per-source
  latest-20 audit history (SQL row bound `page_size * 20`), latest-availability
  semantics and audit-index plans. Other source paths and distributions are not
  established.
- **Thousands of applications over time:** merged evidence records 5,000
  applications; existing analytics tests cover 10,004 in-window applications and
  the disclosed newest-10,000 confirmation sample. This slice bounds advisor
  company report application reads in 500-row batches with 700-app SQLite and
  1,200-app PostgreSQL coverage. Other application modes and long-run
  concurrency remain unproven.
- **Without loading entire datasets into browser memory:** merged scale evidence
  reports bounded headless workspace heap observations for jobs, application
  history and sources. Total browser process memory, peak memory, extended
  sessions and unsampled workspaces remain unproven; this backend slice does not
  establish browser memory passes.
- **Comfortably handle the target volumes (latency):** merged evidence records
  only individual local observations; no numeric latency oracle, p95/p99,
  concurrent-load or production measurement is established. This remains an
  owner decision rather than a passed criterion.
- **Held/overlapping blocker:** the ordinary `/jobs` unusual allowed
  `application_pipeline_status` filter still materializes every profile
  application row and `APPLICATION_PIPELINE_STATUS` audit row in
  `packages/persistence/store.py` `Store.jobs` before filtering. That path
  overlaps named hold #2205 and open PRs #2376, #2359 and #2287, and
  `services/discovery/jobs_query_policy.py` overlaps open PR #2370, so it was
  not edited. Exact scope remains pending Lead disposition.

This is a `Refs #232` slice. MJ-REQ-231/issue #232 remains OPEN/PARTIAL;
canonical acceptance matrices and requirement statuses are unchanged, while the
follow-up planning notes are updated in `planning/IMPLEMENTATION_STATE.json` and
`planning/PR_QUEUE.json` under MJ-REQ-231 / MJ-PR-063. Hosted CI / required, CI
secret scan, independent non-author exact-head review GO, review threads,
readiness, queue/merge and owner decisions remain pending gates.
