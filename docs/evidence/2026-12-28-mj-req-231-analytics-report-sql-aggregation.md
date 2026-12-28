# MJ-REQ-231 / issue #232: bounded profile analytics reads and adversarial attribution (PARTIAL)

Refs #232. Tested executable source: `1eae00449cbc57d838de89fe697ab50ea1f2f545`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`; earlier slice executable
head `4f26f097862993fcd2f4c4b499b15e9b2abcb80d`). This record is documentation
only; its commit does not alter executable or verification inputs. The
requirement remains **PARTIAL** and issue #232 stays open.

## Resumed candidate and slices

The preserved unmerged local candidate `1bc8eeb1bc44c7e3bb400ae2e17a067cf0da7b02`
from `MulattoTech/luna-232-bounded-performance` was resumed on the protected base
as `72bf11742` (window-bounded `JOB_DISCOVERED` and application candidate reads,
with the preserved `docs/evidence/2026-12-27-mj-req-231-analytics-window-bound.json`).
Commit `4f26f097862993fcd2f4c4b499b15e9b2abcb80d` removed the unbounded historical
posting and posting-value-candidate loads in `services/analytics/report.py` by
aggregating source and company-source attribution in SQL, using dialect-safe
JSON string checks and streamed salary-distribution job rows.

Commit `1eae00449cbc57d838de89fe697ab50ea1f2f545` advances the bounded profile
attribution read for adversarial source cardinality:

- Source and company-source top rows are selected in SQL with label joins and
  `LIMIT 100`, instead of aggregating and hydrating every distinct source into
  Python response rows and binding every source id in a separate label lookup.
- Exact `source_effectiveness_total_count`,
  `source_effectiveness_truncated`, `company_source_effectiveness_total_count`
  and `company_source_effectiveness_truncated` metadata are returned.
- When truncated, `attribution_note` (already displayed by the existing
  Analytics view) discloses that the top 100 of N sources/company sources are
  shown, so existing common UI routes remain unchanged while the browser
  receives at most 100 rows per source table.
- Top-row `jobs_with_applications` counts are computed only for the bounded top
  source ids and jobs in the application overlap set; exact attribution
  coverage and source labels are preserved.

## Failing regression before the fix

New adversarial regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_bounds_source_attribution_rows_for_adversarial_source_cardinality`

It seeds 33,000 distinct global sources and 150 distinct company sources on
job-1 in a fresh SQLite store, captures every executed SELECT statement, and
asserts bounded SQL parameters (< 500 placeholders), bounded response rows
(100 per table), exact total counts (33,001 sources; 151 company sources),
exact coverage, and truncation disclosure in `attribution_note`.

Against executable head `e63b2a27c61fdc9d4aa9876b03ac8f2733dbd794` the test
failed with `OperationalError` while SQLite rejected the unbounded label
lookup that bound all 33,001 source ids (SQLite variable limit 32,766). After
the fix it passes with bounded SQL and bounded response rows. The existing
regression `test_report_aggregates_posting_attribution_without_fetching_every_posting`
also still fails on pre-`4f26f0978` code on the per-posting SQL row fetch.

## Exact local checks

Workspace interpreter was prepared with the protected
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree ... -ExpectedHead e63b2a27c...`
(Python 3.12.10 isolated venv, `pip check` clean).

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `12 passed, 4 subtests passed in 10.14s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `46 passed, 64 subtests passed in 36.95s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py`
  -> `5 passed in 56.64s`.
- `.venv/Scripts/python.exe -m tools.verification.catalogue`, `progress validate`,
  `progress_dashboard --check`, `commit_provenance --commit 1eae00449...`,
  `py_compile` and `git diff --check` -> all PASS.

## Guarded synthetic PostgreSQL scale witnesses

Previous slice witness on exact head `4f26f097862993fcd2f4c4b499b15e9b2abcb80d`
(named `slot-2` lease, 10-minute TTL; isolated loopback container disposed as
`mjobs-fixture-9002e3d342e8`): the targeted stated-scale test passed in 17.98s
over 100,000 postings, 10,000 jobs, 2,000 applications, 100 sources and 100,007
candidates, with analytics status 200, six aggregate attribution queries returning
at most 100 rows and 3.5818s elapsed. The resumed candidate `72bf11742` failed the
same seeded PostgreSQL volumes with `psycopg.OperationalError: sending query and
params failed: number of parameters must be between 0 and 65535` while binding
100,000 posting ids. Logs: `issue232-analytics-pg-test-r1-20261228.log` SHA-256
`e46cbb1129cc6c6d42f5a69bf969c8c3583727f025021fb28d266937601b97ba`;
`issue232-analytics-measure-baseline-20261228.log` SHA-256
`ba42a6588a6a02a499e318ebe5c3f697a39643980f4dd4895d129725e9d84b48`.

Adversarial-bound witness on exact tested head
`1eae00449cbc57d838de89fe697ab50ea1f2f545` (named `slot-1` lease, owner
DeepSeek Harness worker `task_d02e0019f995`, dispatch `ctx_cbcd432569cd`,
started 2026-12-28T13:30:50Z, expires 13:45:50Z, released 13:31:21Z, admission
CPU samples 69/50/61, free RAM 18.22 GiB, committed 71%, test exit 0): one
guarded disposable loopback PostgreSQL container (random port and private schema,
512 MiB, 1 CPU, 256 pids, 10-minute TTL, disposed as `mjobs-fixture-35473ad27473`)
ran the targeted stated-scale test on the same seeded 100,000-posting / 10,000-job
/ 2,000-application / 100-source / 100,007-candidate dataset (including seven
malformed metadata rows and 10,000 `JOB_DISCOVERED` audit events). Result:
`1 passed in 26.53s`; analytics status 200, elapsed 5.3047s, eight attribution
queries returning at most 100 rows, 10,000 jobs, 2,000 applications, 100 source
rows and 100 company-source rows with exact expected 100-job / 20-application
(20.0%) counts. Raw log:
`H:/DEV/MJobs-campaign/handoffs/issue232-analytics-adversarial-pg-r1-20261228.log`
SHA-256 `343f5a9413dc5d3ff53cf3415c4e54393937914bb70063a729aff449db8a1983`.
No Redis, full-stack Compose, browser, production data, external provider or
submission was used.

The prior CI run on `e63b2a27c` failed the `Repository / policy and docs` gate
only because `git diff --check HEAD^ HEAD` reported a blank line at EOF in this
evidence file; this version removes that trailing blank line. No manual CI rerun,
audit or queue action was taken.

## Remaining gates and limitations

- MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice and
  does not modify canonical acceptance matrices or planning records.
- The source attribution tables are now capped at 100 rows per table with
  explicit API metadata and `attribution_note` disclosure; salary-distribution
  grouping, jobs timeline and application reads remain separate potential
  adversarial-cardinality limits, and other application modes, deep pagination,
  sustained browser/total process memory, sustained or concurrent latency and
  other posting-consuming views are not proven here.
- Timings are local disposable-container observations, not an SLA or benchmark;
  hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek first-pass
  review, independent non-author exact-head GO, unresolved-thread, queue/merge
  and owner decisions remain pending.
- Open PRs #2343 (#460) and #2369 (#300) touch separate campaign-analytics and
  activity paths; no overlap with these profile analytics report files was found,
  and common UI routes are preserved. The merged #2321 diagnostic guard, #5
  persistence pool, production data, settings, secrets, external providers and
  submissions were untouched.
