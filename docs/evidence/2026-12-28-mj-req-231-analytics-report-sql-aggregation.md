# MJ-REQ-231 / issue #232: bounded profile analytics reads and adversarial cardinality (PARTIAL)

Refs #232. Tested executable source: `e7b96414f842d47eccde92f1cc6ea74d5e596379`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`; earlier executable
heads `3ed38e1e1`, `094cb05ea`, `1e2ccced5`, `82b8f82d1`, `3b7c9bf89`,
`f06368877`, `66f587662`, `a3961be00`, `4640047c3`, `23a998836`,
`1eae00449`, `4f26f0978`). This record is documentation only; its commit does
not alter executable or verification inputs. The requirement remains
**PARTIAL** and issue #232 stays open.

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
- `attribution_note` states the confirmation sample numerator and denominator
  explicitly when truncated (`numerator X, denominator 10,000 applications (of M
  total)`) and states when the complete window was checked. The sample count
  remains the number of active valid reports among sampled applications; the
  excluded older applications are never implied to be zero.

Commit `f06368877406ac87385a7f0530a3637e700f99ac` bounds the large
posting-consuming `/analytics/source-attribution` read path while keeping normal
legacy response keys:

- Candidate evidence is streamed in stable `(job_id, observed_at, id)` order
  with SQL `LIMIT 50,001` and `yield_per=500`, and only deduplicated first
  discovery times, route matches for profile application routes and selected
  posting sources are retained instead of hydrating every historical candidate
  row. `candidate_sample` reports `sampled`, exact `total_count` when truncated
  and `truncated`.
- The existing 5,000-job sample keeps stable `job_id` ordering, exact
  `total_jobs`, `sampled_jobs` and `truncated`. Discovery-speed source rows are
  capped to the top 100 deterministic sorted sources; `sources_total_count` and
  `sources_truncated` are reported and the leader is computed before slicing.
  Per-job tied first-discovery source labels are capped to 20 sorted names with
  `sources_total_count` and `sources_truncated`.
- Source label lookup is chunked in batches of 500 ids and application routes
  are loaded before candidate streaming so only route-matching evidence is
  accumulated. Existing keys and legacy page semantics stay intact.

Commit `3b7c9bf890f6bf64ec3623a38a01976236e2e832` extends the disposable
PostgreSQL stated-scale witness to request the real source-attribution endpoint
and assert these bounds.

Commit `82b8f82d15d45b5074b35c83e4257b09b75cc641` refreshes
`docs/OWNERSHIP_INDEX.json` after the analytics `AREA.md` contract update in
`f06368877`; only the `services/analytics/AREA.md` sha256 entry changed. This
fixes the hosted `Repository / policy and docs` failure on `e58b8e266`
(`Ownership index stale: docs/OWNERSHIP_INDEX.json`) without weakening the
validator.

Commit `1e2ccced533787ff37f846e31ee9b14d5d19cfae` advances the next bounded
deep-read path in `services/analytics/dashboard_metrics.py`:

- Replaces the full profile-application row hydration and full tracking-history
  list with exact SQL state counts (`GROUP BY state`) and 500-application
  keyset batches ordered by application id (`id > last_id LIMIT 500`).
- Validates active user-confirmation reports per bounded application batch,
  ranks latest tracking status per hashed tracking entity in SQL by
  `(sequence DESC, timestamp DESC, id DESC)` with attribution filtering, finds
  external application report evidence through a bounded distinct entity query,
  and sums submitted applications across disjoint batches.
- Response keys and exact metrics semantics stay unchanged (confirmations remain
  exact over every profile application rather than sampled).

Commit `094cb05ea0ccf8251df674b4d54477073c81d774` bounds tracking attribution
reads used by the scoped jobs and application-history page continuations:

- `services/tracking/applications.py` and `services/tracking/jobs.py` now read
  tracking events in deterministic `(timestamp, id)` keyset batches of 500 rows
  (`timestamp > last OR (timestamp == last AND id > last)`) instead of loading
  every status/note/external-report event for page rows in one query. Existing
  tracking semantics, attribution metadata and response shapes are unchanged;
  exact dashboard metrics remain exact, and per-query returned rows are bounded
  to 500.
- This preserves the existing application-history `(created_at DESC, id DESC)`
  tied-sort-key scoped continuation and the jobs score/title tied continuation
  while bounding the attribution enrichment query behind each normal page.

Commit `e7b96414f842d47eccde92f1cc6ea74d5e596379` bounds the remaining profile
analytics deep report reads:

- Job-discovery audit reads use stable `(timestamp, id)` 500-row keyset batches
  with explicit `LIMIT`; match reads use `(job_id, id)` 500-row keyset batches
  over sorted 500-job chunks; salary job lookups use sorted 500-job chunks with
  `LIMIT` and `yield_per=500`. All window totals, timelines, average match and
  salary results remain exact.
- `_salary_distribution` now retains sample lists only for the first 100 sorted
  currency/period groups while still counting every distinct group exactly, so
  adversarial group cardinality cannot materialize every group's sample list.

## Held or overlapping path blocker

The next ordinary-endpoint bounded-read gap was proven on `GET /jobs` with an
unusual allowed `application_pipeline_status` value such as `READY`, `SAVED` or
`NOT_TRACKED`: `packages/persistence/store.py` `Store.jobs` materializes every
profile application row and every `APPLICATION_PIPELINE_STATUS` audit row in
Python before filtering jobs (an inline 1,100-application / 1,100-event probe
returned 1,100 application rows and 900 + 200 event rows for one `READY`
request). That path was not edited because `packages/persistence/store.py`
overlaps open PRs #2376, #2359, #2287 and named hold #2205 (all authored by
`MulattoTech`); `services/discovery/jobs_query_policy.py` also overlaps PR
#2370. Scope was requested from Lead in message `msg_b4232172abf4`; no tracked
files outside the committed slice were modified for this probe.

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

Sampled-confirmation regression:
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

Bounded posting-attribution regressions in
`tests/integration/test_source_attribution_analytics.py`:

- `test_candidate_sample_is_bounded_with_truthful_counts` seeds 50,001 extra
  candidate rows over the 10 fixture rows (total 50,011) on the fixture job.
  Against baseline `66a8db3c9` it failed with `KeyError: 'candidate_sample'`
  after the response hydrated all candidates; after `f06368877` it passes with
  `candidate_sample` sampled `50,000`, total `50,011`, truncated true and a
  captured candidate query containing `LIMIT`.
- `test_fastest_discovery_sources_are_bounded_with_truthful_metadata` adds 100
  observed named sources (103 total). Against baseline `66a8db3c9` it failed
  with `AssertionError: 103 != 100`; after `f06368877` it returns the top 100 in
  deterministic rank order with `sources_total_count` `103` and
  `sources_truncated` true.
- `test_job_tied_source_lists_are_bounded_with_truthful_metadata` adds 25 tied
  sources to `job-tied` (27 tied labels) and asserts 20 sorted labels,
  `sources_total_count` `27` and `sources_truncated` true.

Bounded tied-continuation tracking regressions:

- `tests/integration/test_application_history_pagination_232.py::ApplicationHistoryPagination232Tests::test_tied_history_continuation_bounds_attribution_reads_and_keeps_dashboard_exact`
  seeds the 205 tied-timestamp applications plus 620 notes on one application,
  a valid external report and pipeline statuses across pages. Against baseline
  `e19f32d53` it failed with `AssertionError: 622 not less than or equal to 500`
  on the page tracking query. After `094cb05ea` it passes with deterministic
  `pipeline_status`/`pipeline_attribution`/`external_reports` metadata across
  tied pages, exact dashboard metrics (`unique_jobs` 206,
  `applications_prepared` 205, `applications_submitted` 1, `interviews` 205,
  `offers` 0), and every audit query returning at most 500 rows.
- `tests/integration/test_jobs_pagination_stability.py::JobsPaginationStabilityTests::test_jobs_tied_continuation_bounds_notes_and_preserves_attribution`
  seeds five jobs with tied score/title, dispositions and 620 notes on one job.
  Against baseline `e19f32d53` it failed with `AssertionError: 625 not less than
  or equal to 500`. After `094cb05ea` it passes with deterministic tied page
  order, `tracking.disposition` `SAVED`, deterministic `posting_sources`
  `["synthetic-pagination"]`, and every audit query returning at most 500 rows.

Bounded profile analytics deep-read regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_bounds_deep_discovery_match_and_salary_queries`
seeds 520 additional jobs, discoveries and matches (524 jobs total). Against
baseline `3ed38e1e1` it failed on the unbounded audit_events discovery SELECT;
after `e7b96414f` it passes with exact `jobs.total` 524, `average_match`
`50.0` / `sample_size` 524, `salary_distribution[0].sample_size` 3, and bounded
audit_events / job_matches / canonical_jobs selects (each with a bounded result
or aggregate and at most 510 bind parameters).

Bounded dashboard deep-read regression in
`tests/integration/test_dashboard_metrics_api.py`:
`test_dashboard_metrics_batch_deep_application_history_reads` seeds 600 extra
profile applications plus tracking statuses (interviews, offers, applied), an
external report and a user confirmation. Against baseline `e58b8e266` it failed
with `AssertionError: False is not true : select applications.id,
applications.state, applications.submitted_at, applications.confirmation from
applications where applications.profile_id = ?` because dashboard metrics
hydrated every application and tracking row. After `1e2ccced5` it passes with
exact metrics (`applications_prepared` 603, `applications_submitted` 4,
`confirmations_reported_by_you` 1, `manual_reviews` 11, `interviews` 6,
`offers` 4) and every captured application/audit SELECT bounded by
limit/group/count/row_number.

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
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1` for the verified
starting head `e58b8e266...`: Python 3.12.10 isolated venv, `pip check` clean.

- Policy validator reproduction on `e58b8e266`: `tools.ownership_index --check`
  failed `Ownership index stale: docs/OWNERSHIP_INDEX.json` and
  `tools.ci.check_repository` failed `Public repository policy: FAIL (1 errors)`.
  After regenerating with `tools.ownership_index --write` on `82b8f82d1`:
  `tools.ownership_index --check` -> PASS and `tools.ci.check_repository` ->
  `Public repository policy: PASS (0 errors)`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_dashboard_metrics_api.py tests/integration/test_user_confirmation_api_144.py`
  -> `14 passed, 9 subtests passed in 16.99s` after the dashboard batching
  rewrite.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_dashboard_metrics_api.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `56 passed, 64 subtests passed in 43.48s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py tests/integration/test_mj_req_155_connected_pipeline.py tests/integration/test_pipeline_review_bridge_156.py`
  -> `13 passed in 50.15s`.
- `.venv/Scripts/python.exe -m py_compile services/analytics/dashboard_metrics.py tests/integration/test_dashboard_metrics_api.py`
  and earlier `py_compile` of `report.py`, `source_attribution.py` and analytics
  tests; `git diff --check HEAD^ HEAD`; and verification validators
  (`catalogue`, `progress validate`, `progress_dashboard --check`,
  `commit_provenance`, `tools.ownership_index --check`,
  `tools.ci.check_repository`) -> all PASS on commits `82b8f82d1` and
  `1e2ccced5` and the final docs-only evidence commit.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `19 passed, 4 subtests passed in 17.73s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_application_history_pagination_232.py tests/integration/test_jobs_pagination_stability.py tests/integration/test_dashboard_metrics_api.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `70 passed, 91 subtests passed in 66.14s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py tests/integration/test_mj_req_155_connected_pipeline.py tests/integration/test_pipeline_review_bridge_156.py`
  -> `13 passed in 54.25s`.
- `.venv/Scripts/python.exe -m py_compile services/analytics/report.py tests/unit/test_analytics_report.py`;
  `git diff --check HEAD^ HEAD`; and verification validators
  (`catalogue`, `progress validate`, `progress_dashboard --check`,
  `commit_provenance`, `tools.ownership_index --check`,
  `tools.ci.check_repository`) -> all PASS on `e7b96414f` and the final docs-only
  evidence commit.
- The guarded disposable PostgreSQL stated-scale witness passed on exact
  executable head `e7b96414f842d47eccde92f1cc6ea74d5e596379` (see below), and
  previously on `094cb05ea0ccf8251df674b4d54477073c81d774` and
  `3b7c9bf890f6bf64ec3623a38a01976236e2e832`.

## Guarded synthetic PostgreSQL scale witnesses

Previous exact hands: `4f26f0978` passed the 100,000-posting / 10,000-job /
2,000-application / 100-source / 100,007-candidate stated-scale PostgreSQL fixture
in 17.98s; `1eae00449` passed in 26.53s with eight bounded attribution queries
returning at most 100 rows. The salary head `23a998836` introduced no SQL dialect
change and its PostgreSQL witness was NOT_RUN for lack of an admissible slot.
Prior CI run on `8a9bd657e` passed Repository / policy and docs and CI / required.

The earlier application-bound head `4640047c3` attempt under a named slot hit a
512MiB disposable-container OOM inside the existing `_measure` helper while it
replayed every captured SELECT with an unbounded `SELECT COUNT(*) FROM
(statement)` wrapper. For this slice the helper was bounded: replay runs in a
transaction with `SET LOCAL work_mem = '4MB'`, `max_parallel_workers_per_gather =
0` and `jit = off`, and analytics replay uses `SELECT 1 FROM (statement) AS
measured LIMIT SCALE_SOURCES + 1` (101 rows) instead of the unbounded wrapper.
No container or memory allocation was expanded and the unchanged OOM sequence
was not repeated.

On `f06368877` and then the exact test head `3b7c9bf89`, the modified
stated-scale fixture passed under a fresh named `slot-1` lease (`task_812a18d91cee`,
dispatch `ctx_a38d73566fd6`, CPU samples 59/68/46, 15.8 GiB free, 70% committed,
started 2026-12-28T15:01:07Z, released 2026-12-28T15:01:32Z, test exit 0). The
exact-head run completed in 21.52s and reported the following results, which
remain applicable at `1e2ccced5` because report/source-attribution code and the
PG fixture are unchanged since `3b7c9bf89`:

- Counts: 100 companies, 10,000 jobs, 100,000 postings, 2,000 applications, 100
  sources, 100,007 candidates; seed 8.9089s.
- Profile analytics request: status 200, elapsed 4.0557s, 8 attribution
  queries, maximum 100 attribution rows, `jobs_total` 10,000,
  `applications_total` 2,000, 100 source rows and 100 company-source rows.
- Source-attribution request: status 200, elapsed 1.6149s, 5,000 job rows with
  stable ascending job ids, `candidate_sample` sampled 50,000 of 50,007
  (truncated true), 100 discovery-speed source rows (total 100, not truncated),
  coverage `total_jobs` 10,000 / `sampled_jobs` 5,000 / `first_discovered` 5,000
  / `authoritative_posting` 0 / `application_source` 0.

Raw exact-head log: `issue232-analytics-posting-pg-20261228.log` SHA-256
`17c8de38fb41f8ad26a711889953fb9c37729b3390a07801405383257122d29c`; the earlier
`f06368877` run log is `issue232-analytics-posting-pg-r1-20261228.log` SHA-256
`41ad4cb0b9b835cb1026f251a48a9f36f7b86b1e0dfca714bc109c5d3b92d6ff`.

On `094cb05ea0ccf8251df674b4d54477073c81d774` the modified bounded fixture
passed again under a fresh named `slot-1` lease (owner `task_d0a8207f6ae5`,
dispatch `ctx_aa69e852b742`, CPU samples 59/51/56, 17.44 GiB free, 69% committed,
started 2026-12-28T15:38:13Z, released 2026-12-28T15:38:41Z, test exit 0) in
23.30s. An initial admission attempt was refused by the fixture guard because
another profile fixture was running; after a read-only audit showed none, the
bounded fixture ran without repeating any unbounded replay or expanding memory.
Results: counts 100 companies / 10,000 jobs / 100,000 postings / 2,000
applications / 100 sources / 100,007 candidates (seed 9.6911s); application
history page 1 elapsed 0.0853s with 40 rows and 2,000 total; jobs page 1 0.2892s;
profile analytics status 200 in 4.8373s with 8 attribution queries and max 100
rows; source attribution status 200 in 1.5558s with 5,000 jobs, candidate sample
50,000 of 50,007 truncated and 100 sources. Raw exact-head log:
`issue232-analytics-tracking-pg-20261228.log` SHA-256
`fd2c0aa5c2210b7d7f4da4963ce69d2a6528c98ce2cf78b140cd6fdeb21e64a6`.

On `e7b96414f842d47eccde92f1cc6ea74d5e596379` the bounded fixture passed again
under a fresh named `slot-1` lease (owner `task_b90cb26e8b9d`, dispatch
`ctx_08a8f891e808`, CPU samples 68/66/47, 18.95 GiB free, 66% committed, started
2026-12-28T15:49:56Z, released 2026-12-28T15:50:22Z, test exit 0) in 21.04s:
counts 100 companies / 10,000 jobs / 100,000 postings / 2,000 applications /
100 sources / 100,007 candidates (seed 7.9804s); jobs page 1 0.2642s;
application-history page 1 0.0330s; profile analytics status 200 in 4.3446s
with 8 attribution queries and max 100 rows; source attribution status 200 in
1.4992s with 5,000 jobs and candidate sample 50,000 of 50,007 truncated. Raw
log: `issue232-analytics-deepread-pg-20261228.log` SHA-256
`4d661470b80f22e7c8d4799cb15990c824bd7a60cfcabfacae74f331a1696838`.

## Remaining gates and limitations

- MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice and
  does not modify canonical acceptance matrices or planning records.
- Application total, timeline, state counts, manual-attempt counts and
  tracking-status rates are exact and SQL-bounded; on datasets above 10,000
  in-window applications, confirmation count and attribution use the disclosed
  bounded newest sample, with confirmation carrying explicit numerator,
  denominator, total and truncation fields plus note disclosure. Exact
  confirmation aggregation remains intentionally not attempted because stored
  payload validation is required by its contract. Salary distribution and profile
  report source attribution tables are capped at 100 rows with disclosure.
  `/analytics/source-attribution` is bounded to 5,000 stable-ordered jobs,
  50,000 source-ordered posting candidates, 100 sorted discovery-speed sources
  and 20 tied source labels per job with truthful totals/truncation. Dashboard
  metrics read application history in 500-row keyset batches with exact SQL
  state/tracking aggregates while keeping exact confirmation counts and the
  existing response shape. Jobs and application-history page continuations read
  tracking attribution events in deterministic `(timestamp, id)` 500-row keyset
  batches, preserving tied sort-key continuity and exact metadata. Profile
  analytics report discovery, match and salary job reads use 500-row keyset or
  id batches with explicit limits and retains salary samples only for the first
  100 sorted groups. The `/jobs` unusual `application_pipeline_status` filter
  remains blocked on the overlapping/held `packages/persistence/store.py` path
  described above pending Lead scope. Other application modes, deep pagination
  beyond the exercised pages, sustained browser/total process memory, sustained
  or concurrent latency, and other posting-consuming views remain unproven.
- Timings are local disposable-container or SQLite observations, not an SLA or
  benchmark; hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek
  first-pass review, independent non-author exact-head GO, unresolved-thread,
  readiness, queue/merge and owner decisions remain pending.
- Open PRs #2343 (#460) and #2369 (#300) touch separate campaign-analytics and
  activity paths; no path overlap. PRs #2299, #2269, #2019 and #2205 were
  preserved untouched; common UI routes are unchanged. The merged #2321
  diagnostic guard, #5 persistence pool, production data, settings, secrets,
  external providers and submissions were untouched.
