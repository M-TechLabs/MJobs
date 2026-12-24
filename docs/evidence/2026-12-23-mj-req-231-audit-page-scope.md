# MJ-REQ-231 / #232: page-scoped audit history and index schema parity

Base: `origin/main` bf786fd918a67ab90220743296648dab08b1603a. Database: SQLite only. No timings were measured or are claimed.

## Gap

- `ix_audit_events_action_entity_timestamp` existed only in the Alembic migration
  from PR #1934, not in the SQLAlchemy metadata used by `Store.migrate()` and
  test fixtures, so fresh SQLite schemas and the scale regression still executed
  `SCAN audit_events`.
- The company-source page history query filtered only by action and the JSON
  `company_source_id`. On the 3,000-source fixture it evaluated `json_extract`
  77,000 times for one 40-row page because every stored source's history action
  matched before the JSON source filter.

## Change

- Declared the existing migration index on
  `audit_events(action, entity_id, timestamp)` in `packages/persistence/models.py`.
- Scoped the page history query to the page's `entity_id` values (company ids for
  discovery/import actions, source ids for monitoring/refresh/migration actions)
  in addition to the existing JSON source filter. Returned events and ordering
  are unchanged; only rows that cannot belong to a page source are skipped by
  the index.

## Deterministic checks (3,000 sources, 500 companies, first page limit 40)

- Query plans: both audit queries report
  `SEARCH audit_events USING INDEX ix_audit_events_action_entity_timestamp (action=? AND entity_id=?)`;
  neither reports `SCAN audit_events`.
- History query JSON parses for one page: 77,000 before, 3,050 after. The page's
  companies hold 42 sources x 25 events = 1,050 history rows; the regression test
  bounds the parse count to at most 3x that (3,150).
- Returned history rows: 800 (`40 * 20`) unchanged. Per-source latest-20
  ordering, isolation, availability and profile-company association tests pass.

## Commands

- `python -m pytest -q tests/integration/test_company_source_view_scale_232.py tests/integration/test_company_source_view_pagination.py tests/integration/test_audit_events_scan_index_migration.py tests/integration/test_company_context.py`: 18 passed, 38 subtests passed.
- `python -m pytest -q <26 affected company-source integration/unit files>`: 258 passed, 19 skipped, 128 subtests passed.
- `python -m tools.verification.catalogue`: PASS; `python -m tools.verification.progress validate`: PASS; `python -m tools.verification.progress_dashboard --check`: CURRENT; `git diff --check`: clean.
- PostgreSQL / Redis / browser / Docker: NOT_RUN. Ruff: NOT_RUN (not installed).

## Still open for MJ-REQ-231

- PostgreSQL query plan and migration behavior are NOT_RUN; no PostgreSQL-specific improvement is claimed.
- No elapsed-time benchmark was measured.
- The profile-company association audit query still scans the profile's
  discovery/enrollment events (`entity_id = profile_id`) before filtering by page
  company ids; its result rows are bounded, but scan work grows with profile history.
- History query work now scales with sources in the page's companies rather than
  all stored sources; a page spanning many companies still includes all matching
  actions for those companies' entities.
- Unchanged contract gaps: unpaginated `/company-sources/view` without pagination
  params, company workspace source listing, the other stated volumes (postings,
  canonical jobs, applications), and browser memory are not covered by this slice.

Keep #232 open. Any PR uses `Refs #232`.
