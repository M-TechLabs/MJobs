# MJ-REQ-231 / issue #232: bounded profile analytics reads and adversarial cardinality (PARTIAL)

Refs #232. Tested executable source: `66f587662c052d5168c435b200658115e85c3305`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`; earlier executable
heads `a3961be00`, `4640047c3`, `23a998836`, `1eae00449`, `4f26f0978`). This
record is documentation only; its commit does not alter executable or
verification inputs. The requirement remains **PARTIAL** and issue #232 stays
open.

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
  unchanged). `attribution_note` states that application total, timeline,
  state/attempt-based and tracking-status rates are exact while confirmation
  count and attribution use the newest N of M applications in the window.

Commit `66f587662c052d5168c435b200658115e85c3305` makes the remaining sampled
confirmation count explicit instead of leaving a bare numerator:

- Exact SQL grouping for active confirmations was evaluated and rejected:
  `active_report_ids` accepts a latest `APPLICATION_USER_CONFIRMATION_RECORDED_V1`
  only after `_validate_stored_payload` verifies the stored request id, ISO
  timestamp parsing with timezone, URL parsing and text/reference validation.
  Those checks cannot be faithfully represented as a bounded cross-dialect SQL
  aggregate, and counting latest events without them would violate the contract
  to never count malformed evidence or fall back to an earlier report.
- Keeps `confirmations_reported_by_you` numeric for existing API/UI consumers
  and adds `confirmations_reported_by_you_sample` with `numerator`,
  `denominator` (applications in the checked eligible newest-application
  sample), `total_applications` and `truncated`.
- `attribution_note` now states the confirmation sample numerator and
  denominator explicitly when truncated (`numerator X, denominator 10,000
  applications (of M total)`) and states when the complete window was checked.
  The sample count remains the number of active valid reports among sampled
  applications; the excluded older applications are never implied to be zero.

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

Tracking-status regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_aggregates_tracking_statuses_beyond_application_sample`.

It seeds 10,001 bulk applications plus the three seeded applications (10,004
total) and records an `INTERVIEW` status on the lowest-id bulk application that
sorts outside the newest-10,000 sample. Against baseline `e1275b64e` it failed
with `AssertionError: {'value': None, 'numerator': 0, 'denominator': 0} != {'value': 50.0, 'numerator': 2, 'denominator': 4}`.
It now asserts exact rates `50.0` (2/4) and `25.0` (1/4), preserved
confirmation/attribution sample disclosure, and a bounded SQL aggregate query
containing `row_number() over` and `group by`.

New sampled-confirmation regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_ties_sampled_confirmation_count_to_eligible_sample`.

It seeds the same 10,001 bulk applications (10,004 total) and records valid user
confirmations on the newest bulk application (inside the newest-10,000 sample)
and on the lowest-id bulk application (outside the sample). Against baseline
`3773c1df1` it failed with `AssertionError: 'Confirmation count uses the same
eligible sample: numerator 1, denominator 10,000 applications (of 10,004
total).' not found in ...`, which exposed the missing explicit numerator/denominator
tie even though the bare count `1` was returned with only generic sampling prose.
After the fix it asserts `confirmations_reported_by_you` `1`,
`confirmations_reported_by_you_sample` numerator `1`, denominator `10,000`,
`total_applications` `10,004`, `truncated` true, and the explicit note sentence.
Complete-window, tracking-sample and empty-profile tests also assert the new
sample block.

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
head (`3773c1df1...` on this slice; `e1275b64e...` and `8a9bd657e...` on the
prior slices): Python 3.12.10 isolated venv, `pip check` clean.

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `18 passed, 4 subtests passed in 15.20s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `52 passed, 64 subtests passed in 42.20s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py`
  -> `5 passed in 40.18s`.
- `.venv/Scripts/python.exe -m py_compile services/analytics/report.py tests/unit/test_analytics_report.py`,
  `git diff --check HEAD^ HEAD`, and the verification validators
  (`catalogue`, `progress validate`, `progress_dashboard --check`,
  `commit_provenance --commit 66f587662...`) -> all PASS.
- This response-shape slice introduces no SQL dialect change; the prior
  `a3961be00` PostgreSQL dialect compilation of the probe, tracked-status
  aggregate and legacy fallback SQL passed locally. No exact-head PostgreSQL
  runtime witness was run: the prior `4640047c3` attempt OOM-killed the 512MiB
  disposable container inside the existing test helper re-execution, so per the
  dispatch instruction that fixture sequence was not repeated.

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
  in-window applications, confirmation count and attribution use the disclosed
  bounded newest sample, with confirmation now carrying explicit numerator,
  denominator, total and truncation fields plus note disclosure. Exact
  confirmation aggregation remains intentionally not attempted because stored
  payload validation is required by its contract. Salary distribution and source
  attribution tables are capped at 100 rows with disclosure. Other application
  modes, deep pagination, sustained browser/total process memory, sustained or
  concurrent latency, and other posting-consuming views remain unproven.
- Timings are local disposable-container or SQLite observations, not an SLA or
  benchmark; hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek
  first-pass review, independent non-author exact-head GO, unresolved-thread,
  readiness, queue/merge and owner decisions remain pending.
- Open PRs #2343 (#460) and #2369 (#300) touch separate campaign-analytics and
  activity paths; no path overlap. PRs #2299, #2269, #2019 and #2205 were
  preserved untouched; common UI routes are unchanged. The merged #2321
  diagnostic guard, #5 persistence pool, production data, settings, secrets,
  external providers and submissions were untouched.
