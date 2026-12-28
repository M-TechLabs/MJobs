# MJ-REQ-231 / issue #232: bounded profile analytics reads and adversarial cardinality (PARTIAL)

Refs #232. Tested executable source: `a3961be00015fefb031f5e776cce32fa033cd1cf`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`; earlier executable
heads `4640047c3`, `23a998836`, `1eae00449`, `4f26f0978`). This record is
documentation only; its commit does not alter executable or verification inputs.
The requirement remains **PARTIAL** and issue #232 stays open.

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

Commit `4640047c389a037abbd4c1f77ff1b503eb5b721c` advanced server-side application
row processing in profile analytics:

- Removed the unbounded in-window application row hydration. Exact UTC-window
  aggregates compute application total and daily timeline (bounded to `days`, at
  most 365 groups), state counts (bounded by the application state enum), and
  manual-attempt numerator/denominator in SQL.
- Introduced the deterministic newest-application sample bounded to 10,000 rows
  (`_MAX_APPLICATION_ROWS`) for per-application metrics, with
  `applications_sample_size` / `applications_truncated` metadata and
  `attribution_note` disclosure.
- Added dialect-aware UTC application timestamp expressions (PostgreSQL
  `TIMESTAMPTZ` cast/timezone conversion; SQLite `unixepoch(..., 'subsec')` and
  `strftime`) so the bounded queries keep the existing window semantics.

Commit `a3961be00015fefb031f5e776cce32fa033cd1cf` advances tracking-status
exactness beyond that 10,000-row sample:

- Removes sampled tracking-status rates. A bounded SQL aggregate over
  `audit_events` `APPLICATION_PIPELINE_STATUS` events joins their validated
  `application_context` ownership fields (`profile_id`, `application_id`,
  `target`) to in-window applications, ranks the latest status per application
  with `row_number()` ordered by `(sequence DESC, timestamp DESC, id DESC)`, and
  groups status counts. The result rows are bounded by the pipeline-status enum;
  interview and rejection numerators/denominators are exact for all in-window
  applications.
- Legacy tracking events written before ownership context existed are detected
  by a bounded existence probe and handled by a hash-addressed fallback that
  pages in-window application ids in bounded batches of 500, aggregates latest
  status per tracking entity in SQL, and preserves the prior
  `list_application_tracking` semantics.
- Confirmation count and attribution remain on the disclosed newest-10,000
  application sample (`applications_sample_size` / `applications_truncated`
  unchanged). `attribution_note` now states that application total, timeline,
  state/attempt-based and tracking-status rates are exact while confirmation
  count and attribution use the newest N of M applications in the window.

## Failing regressions before fixes

Application row-processing regression from the prior slice:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_bounds_application_row_processing_with_truthful_totals`.

It seeds 10,001 additional in-window applications plus the three existing
applications (10,004 total) and asserts bounded application SQL, exact total and
timeline sum, truthful sample/truncation metadata, exact state/attempt rates,
exact tracking-status rates, and disclosure. Against baseline head `8a9bd657e`
it failed with `AssertionError: None != 10000` (unbounded fetch). Against baseline
`e1275b64e` after updating its tracking expectations it failed with sampled rates
`None 0/0` instead of exact `33.3 1/3`; after `a3961be00` it passes.

New tracking-status regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_aggregates_tracking_statuses_beyond_application_sample`.

It seeds 10,001 bulk applications plus the three seeded applications (10,004
total) and records an `INTERVIEW` status on the lowest-id bulk application that
sorts outside the newest-10,000 sample. Against baseline `e1275b64e` it failed
with `AssertionError: {'value': None, 'numerator': 0, 'denominator': 0} != {'value': 50.0, 'numerator': 2, 'denominator': 4}`.
It now asserts exact rates `50.0` (2/4) and `25.0` (1/4), preserved
confirmation/attribution sample disclosure, and a bounded SQL aggregate query
containing `row_number() over` and `group by`.

Companion regressions:
`test_report_preserves_legacy_tracking_statuses_without_ownership_context`
(proves context-less legacy hash-addressed statuses remain counted) and
`test_report_counts_only_latest_tracking_status_outcomes` (proves superseding
and explicit-clear statuses follow latest-event semantics). Earlier regressions
remain green: `test_report_bounds_salary_distribution_rows_for_adversarial_metadata_cardinality`
(250 groups; baseline returned 251 rows),
`test_report_bounds_source_attribution_rows_for_adversarial_source_cardinality`
(33,000 global / 150 company sources; baseline SQLite OperationalError), and
`test_report_aggregates_posting_attribution_without_fetching_every_posting`
(pre-`4f26f0978` per-posting SQL fetch).

## Exact local checks

Workspace interpreter was prepared with the protected
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1` for the verified exact
head (`e1275b64e...` on this slice; `8a9bd657e...` on the prior slice): Python
3.12.10 isolated venv, `pip check` clean.

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `17 passed, 4 subtests passed in 13.88s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `51 passed, 64 subtests passed in 39.93s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py`
  -> `5 passed in 40.21s`.
- `.venv/Scripts/python.exe -m py_compile services/analytics/report.py tests/unit/test_analytics_report.py`,
  `git diff --check HEAD^ HEAD`, and the verification validators
  (`catalogue`, `progress validate`, `progress_dashboard --check`,
  `commit_provenance --commit a3961be00...`) -> all PASS.
- PostgreSQL dialect compilation of the new probe, tracked-status aggregate and
  legacy fallback SQL passed locally. No exact-head PostgreSQL runtime witness
  was run: the prior `4640047c3` attempt OOM-killed the 512MiB disposable
  container inside the existing test helper re-execution, so per the dispatch
  instruction that fixture sequence was not repeated.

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
the exact-head PostgreSQL runtime witness for this slice remains
NOT_RUN/NOT_PROVEN. Raw log: `issue232-analytics-application-pg-r1-20261228.log`
SHA-256 `0aa3c727aec10cd34b5d5a3767b02b77ae9baffff6d2289ad9a7e0f5754f8722`.

## Remaining gates and limitations

- MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice and
  does not modify canonical acceptance matrices or planning records.
- Application total, timeline, state counts, manual-attempt counts and
  tracking-status rates are exact and SQL-bounded; on datasets above 10,000
  in-window applications, confirmation count and attribution still use the
  disclosed bounded newest sample. Salary distribution and source attribution
  tables are capped at 100 rows with disclosure. Other application modes, deep
  pagination, sustained browser/total process memory, sustained or concurrent
  latency, and other posting-consuming views remain unproven.
- Timings are local disposable-container or SQLite observations, not an SLA or
  benchmark; hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek
  first-pass review, independent non-author exact-head GO, unresolved-thread,
  readiness, queue/merge and owner decisions remain pending.
- Open PRs #2343 (#460) and #2369 (#300) touch separate campaign-analytics and
  activity paths; no path overlap. PRs #2299, #2269, #2019 and #2205 were
  preserved untouched; common UI routes are unchanged. The merged #2321
  diagnostic guard, #5 persistence pool, production data, settings, secrets,
  external providers and submissions were untouched.
