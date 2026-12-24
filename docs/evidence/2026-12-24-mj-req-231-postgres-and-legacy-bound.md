# MJ-REQ-231 / #232: bounded legacy company-source view and PostgreSQL verification

Date: 2026-12-24 UTC. Base: `origin/main` `754ee233da0a2d488998aff7064b097348d48b6d`.
Code/test head: `2cdc8f3adce2b102eb21a6c0d6aaa992d73b2dbd`.
MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice.

## Changes

- `apps/api/main.py`: `GET /company-sources/view` without `limit`/`cursor` is now
  bounded to the first 100 rows (`COMPANY_SOURCE_LEGACY_PAGE_SIZE`) through the
  existing page helper. While the complete result fits in that page (at most
  100 rows), the legacy `{"company_sources": [...]}` body is unchanged. When
  truncated, the response includes the existing pagination fields
  (`total_count`, `limit`, `has_more`, `next_cursor`) so remaining rows stay
  reachable under the existing profile-scoped cursor validation. The browser
  already sends `limit=40` on every company-source request.
- `tests/integration/test_company_source_view_scale_232.py`: generalized the
  row-limit assertions and added a 3,000-source legacy-request regression:
  bounded to 100 rows, identical to an explicit `limit=100` page, with a
  follow-up cursor returning the row at offset 100.
- `tests/integration/test_audit_events_scan_index_migration_postgres.py`:
  deterministic PostgreSQL test (runs when `MJOBS_TEST_POSTGRES_URL` is set).
  Verifies one Alembic head, `20261222au01` parent `20261221cp01`, upgrade to
  head creates `ix_audit_events_action_entity_timestamp` on
  `audit_events(action, entity_id, timestamp)`, downgrade to the parent removes
  it, and re-upgrade restores it.
- `tests/integration/test_company_source_view_scale_232_postgres.py`: opt-in
  bounded PostgreSQL probe (`MJOBS_RUN_MJREQ231_TIMING=1`) using 400 companies,
  2,000 company sources and about 58,400 audit rows, page size 40. It verifies
  small (40-source) versus large (2,000-source) page payload equality with
  `quality` excluded, bounded SQL rows (history `LIMIT 800`, latest availability
  `LIMIT 40`, every other SELECT returns at most 40 rows), the PostgreSQL plan
  uses `ix_audit_events_action_entity_timestamp` (Bitmap Index Scan via Bitmap
  Heap Scan, no `Seq Scan on audit_events`), latest-current-endpoint
  availability decisions, and the bounded 100-row legacy response
  (`total_count=2000`, `has_more=true`, `next_cursor` present). Elapsed values
  are printed observations only; no elapsed threshold is asserted.
- No migration was added. `20261222au01` is the single migration head on main.
  Open PR #2004 adds `20261223ak01` (parent `20261222au01`) and stacked PR
  #2019 adds `20261224aa01`; adding another migration on the same parent would
  create a migration-head conflict.

## Commands and results on the exact code/test tree

Targeted SQLite tests:

```text
python -m pytest -q tests/integration/test_company_source_view_scale_232.py tests/integration/test_company_source_view_pagination.py tests/integration/test_audit_events_scan_index_migration.py tests/integration/test_company_workspace.py tests/integration/test_company_source_view.py
```

Result: **51 passed, 4 skipped, 44 subtests passed in 55.43s**. The 4 skips are
existing optional PostgreSQL subclasses in those files; they are not counted as
passes. Earlier development runs exposed and corrected a test-comparison
assertion (service rows do not carry the route's context fields) and an
`ANALYZE` table-name literal (`company_sources` versus the model table
`company_job_sources`); the run above is the final exact-tree run.

Disposable PostgreSQL run (one heavy run, one process, guard-owned container,
10-minute TTL; another worker was timing unit tests concurrently, so elapsed
values are contended observations and not benchmark evidence):

```text
$env:MJOBS_RUN_MJREQ231_TIMING='1'
python -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 -- python -m pytest -q -s tests/integration/test_audit_events_scan_index_migration_postgres.py tests/integration/test_company_source_view_scale_232_postgres.py
```

Result: **2 passed in 11.16s**, followed by `Disposed PostgreSQL fixture
mjobs-fixture-4f862b0aa503`. Printed observation (plan lines excerpted):

```text
MJREQ231_POSTGRES_RESULT {'sources': 2000, 'companies': 400, 'audit_rows_approx': 58400, 'page_size': 40, 'small_samples_s': [0.4651, 0.3398, 0.3415], 'large_samples_s': [0.4287, 0.4681, 0.4082], 'small_median_s': 0.3415, 'large_median_s': 0.4287, 'history_plan': ['Limit  (cost=1646.24..1688.74 rows=800 width=164)', '  ->  Incremental Sort  (cost=1646.24..1703.14 rows=1071 width=164)', "        Sort Key: (((audit_events.payload ->> 'company_source_id'::text))::character varying), (row_number() OVER (?))", "        Presorted Key: (((audit_events.payload ->> 'company_source_id'::text))::character varying)", '        ->  WindowAgg  (cost=1646.04..1672.79 rows=1071 width=164)', '              Run Condition: (row_number() OVER (?) <= 20)', '              ->  Sort  (cost=1646.02..1648.69 rows=1071 width=156)', "                    Sort Key: (((audit_events.payload ->> 'company_source_id'::text))::character varying), audit_events.\"timestamp\" DESC, audit_events.id DESC", '                    ->  Bitmap Heap Scan on audit_events  (cost=304.76..1592.12 rows=1071 width=156)', ... '                          ->  Bitmap Index Scan on ix_audit_events_action_entity_timestamp  (cost=0.00..304.28 rows=5356 width=0)', ...]}
```

The history plan used `Bitmap Index Scan on ix_audit_events_action_entity_timestamp`
with the leading `action` and `entity_id` conditions, then applied the
`payload->>'company_source_id'` filter on the page's source IDs. Both the
PostgreSQL migration test and the bounded legacy response check passed in the
same run.

Repository checks (final tree):

```text
python -m tools.verification.catalogue                 -> PASS
python -m tools.verification.progress validate         -> PASS
python -m tools.verification.progress_dashboard --check -> CURRENT
python -m tools.ci.check_repository                    -> PASS (0 errors)
python -m tools.ownership_index --check                -> current
python -m tools.verification.commit_provenance --commit HEAD -> PASS (4 source files)
python -m py_compile <edited and new Python files>     -> PASS
git diff --check                                       -> PASS
```

## Limitations and remaining gaps

- Hosted CI on the PR head and independent non-author review are NOT_RUN here;
  they are pending publication. No local gitleaks binary was run; the CI
  secret-scan job is the scanner for this change. No local Docker gitleaks run
  was performed.
- Browser/Playwright checks and screenshots are NOT_RUN: no web files changed
  and the task prohibits GUI windows. Browser memory was not measured.
- PostgreSQL validation covers 2,000 company sources and about 58,400 audit
  rows in one modest, contended, single-process fixture. It is not a full
  hundreds-of-thousands-postings, tens-of-thousands-jobs or
  thousands-of-applications run, and it is not a sustained-load benchmark.
- The profile-company association audit query's result rows are bounded to at
  most 40 (verified by the row-limit assertion), but its PostgreSQL plan was
  not separately asserted or recorded.
- Company workspace source listing (`build_company_workspace` calls
  `list_company_source_view(company_id=...)`) still returns all sources of one
  company, and `GET /company-sources` registry listing remains unpaginated.
  Bounding either needs an explicit contract/UI disclosure, so both remain open.
- Legacy `/company-sources/view` requests without `limit`/`cursor` still return
  only `{"company_sources": [...]}` while the result fits in 100 rows; paging
  metadata appears only when truncation occurs (101 or more sources). Callers
  should send `limit`/`cursor` explicitly to page large datasets.
- Full local suites, full integration/browser/Redis runs, and the other stated
  volumes remain NOT_RUN. Canonical planning and acceptance matrices were not
  modified; MJ-REQ-231 remains PARTIAL.

No live credentials, external submissions, paid services, owner decisions,
settings/secrets/rulesets changes, force-pushes or deletes were used. No files
under `C:\Tools\Diagnostics` or old evidence folders were opened, no GUI or
Docker Desktop/long-lived host process was started, and the disposable
PostgreSQL container was removed by the fixture guard.
