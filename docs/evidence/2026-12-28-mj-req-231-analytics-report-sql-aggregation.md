# MJ-REQ-231 / issue #232: bounded profile analytics reads and adversarial cardinality (PARTIAL)

Refs #232. Tested executable source: `4640047c389a037abbd4c1f77ff1b503eb5b721c`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`; earlier executable
heads `23a998836`, `1eae00449`, `4f26f0978`). This record is documentation only;
its commit does not alter executable or verification inputs. The requirement
remains **PARTIAL** and issue #232 stays open.

## Resumed candidate and slices

The preserved unmerged candidate `1bc8eeb1b` from `MulattoTech/luna-232-bounded-performance`
was resumed as `72bf11742` (window-bounded audit/application candidate reads,
with preserved `docs/evidence/2026-12-27-mj-req-231-analytics-window-bound.json`).
Commit `4f26f0978` removed unbounded historical posting/value-candidate reads in
`services/analytics/report.py` by aggregating source/company-source attribution
in SQL with dialect-safe JSON string checks and streamed salary rows.

Commit `1eae00449` bounded source attribution rows for adversarial source
cardinality via SQL top-N with label joins, `*_total_count`/`*_truncated` metadata
and `attribution_note` disclosure. Commit `23a998836` bounded `salary_distribution`
to the first 100 sorted currency/period groups with exact total/truncation metadata
and note disclosure; job/application timelines were already bounded by `days`.

Commit `4640047c389a037abbd4c1f77ff1b503eb5b721c` advances the documented
server-side application row processing in profile analytics:

- Removes the unbounded in-window application row hydration. Exact UTC-window
  aggregates now compute application total and daily timeline (bounded to
  `days`, at most 365 groups), state counts (bounded by the application state
  enum), and manual-attempt numerator/denominator in SQL.
- Per-application tracking-status, confirmation and attribution processing uses
  a deterministic newest-application sample bounded to 10,000 rows
  (`_MAX_APPLICATION_ROWS`).
- Adds `applications_sample_size` and `applications_truncated` metadata. When
  truncated, `attribution_note` (already displayed by the Analytics view)
  discloses that application total/timeline/state-and-attempt rates are exact
  while tracking-status rates, confirmation count and attribution use the newest
  N of total applications in the window.
- Uses dialect-aware UTC application timestamp expressions (PostgreSQL
  `TIMESTAMPTZ` cast/timezone conversion; SQLite `unixepoch(..., 'subsec')` and
  `strftime`) so the bounded queries keep the existing window semantics.

## Failing regressions before fixes

New application regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_bounds_application_row_processing_with_truthful_totals`

It seeds 10,001 additional in-window applications plus the three existing
applications (10,004 total) and asserts bounded application SQL, exact total and
timeline sum, truthful sample/truncation metadata, exact state/attempt rates,
sampled tracking-status rates, and disclosure. Against baseline head
`8a9bd657e` it failed with `AssertionError: None != 10000` (no bounded metadata;
application row fetch was unbounded). After the fix it passes.

Earlier regressions remain green:
`test_report_bounds_salary_distribution_rows_for_adversarial_metadata_cardinality`
(250 groups; baseline returned 251 rows),
`test_report_bounds_source_attribution_rows_for_adversarial_source_cardinality`
(33,000 global / 150 company sources; baseline SQLite OperationalError), and
`test_report_aggregates_posting_attribution_without_fetching_every_posting`
(pre-`4f26f0978` per-posting SQL fetch).

## Exact local checks

Workspace interpreter was prepared with the protected
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree ... -ExpectedHead 8a9bd657e...`
(Python 3.12.10 isolated venv, `pip check` clean).

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `14 passed, 4 subtests passed in 16.84s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `48 passed, 64 subtests passed in 38.26s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py`
  -> `5 passed in 45.10s`.
- `.venv/Scripts/python.exe -m tools.verification.catalogue`, `progress validate`,
  `progress_dashboard --check`, `commit_provenance --commit 4640047c3...`,
  `py_compile` and `git diff --check HEAD^ HEAD` -> all PASS.

## Guarded synthetic PostgreSQL scale witnesses

Previous exact hands: `4f26f0978` passed the 100,000-posting / 10,000-job /
2,000-application / 100-source / 100,007-candidate stated-scale PostgreSQL fixture
in 17.98s; `1eae00449` passed in 26.53s with eight bounded attribution queries
returning at most 100 rows. The salary head `23a998836` introduced no SQL dialect
change and its PostgreSQL witness was NOT_RUN for lack of an admissible slot.
Prior CI run on `8a9bd657e` passed Repository / policy and docs and CI / required.

The application-bound head `4640047c3` was attempted under named `slot-1` lease
(owner `task_ce4e5260d991`, dispatch `ctx_b4978ad09aec`, CPU samples 38/54/42,
20.34 GiB free, 67% committed, 10-minute TTL, released 2026-12-28T14:14:31Z)
against the existing stated-scale PostgreSQL fixture. The analytics request call
returned before the existing test helper `_measure` failed at line 172 while
re-executing captured SELECT statements: the 512MiB disposable container was
OOM-killed (`server closed the connection unexpectedly`, `oom_killed=true`), so
the test aborted before asserting the response. Per the dispatch instruction not
to repeat the 512MiB OOM fixture, no further heavy PostgreSQL run was performed;
the exact-head PostgreSQL witness for this slice remains NOT_RUN/NOT_PROVEN.
PostgreSQL dialect SQL compiled successfully for the new bounded expressions
(`CAST(created_at AS TIMESTAMP WITH TIME ZONE)` and
`to_char(timezone(...), 'YYYY-MM-DD')`), and the SQLite focused/affected
regressions plus prior exact-SQL PostgreSQL witness on `1eae00449` passed. Raw
log: `issue232-analytics-application-pg-r1-20261228.log` SHA-256
`0aa3c727aec10cd34b5d5a3767b02b77ae9baffff6d2289ad9a7e0f5754f8722`.

## Remaining gates and limitations

- MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice and
  does not modify canonical acceptance matrices or planning records.
- Application total, timeline, state counts and manual-attempt counts are exact
  and SQL-bounded; on datasets above 10,000 in-window applications, tracking-status
  rates, confirmation count and attribution use the disclosed bounded newest sample.
  Salary distribution and source attribution tables are capped at 100 rows with
  disclosure. Other application modes, deep pagination, sustained browser/total
  process memory, sustained or concurrent latency, and other posting-consuming
  views remain unproven.
- Timings are local disposable-container observations, not an SLA or benchmark;
  hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek first-pass
  review, independent non-author exact-head GO, unresolved-thread, readiness,
  queue/merge and owner decisions remain pending.
- Open PRs #2343 (#460) and #2369 (#300) touch separate campaign-analytics and
  activity paths; no path overlap. PRs #2299, #2269, #2019 and #2205 were
  preserved untouched; common UI routes are unchanged. The merged #2321
  diagnostic guard, #5 persistence pool, production data, settings, secrets,
  external providers and submissions were untouched.
