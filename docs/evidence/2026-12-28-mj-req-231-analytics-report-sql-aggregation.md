# MJ-REQ-231 / issue #232: bounded profile analytics reads and adversarial cardinality (PARTIAL)

Refs #232. Tested executable source: `23a99883669bc59196391682e7a261c5b83da6bd`
(protected base `c12568c809948de3e22c791e58b0e5cd004dda6f`; earlier executable
heads `1eae00449cbc57d838de89fe697ab50ea1f2f545` and
`4f26f097862993fcd2f4c4b499b15e9b2abcb80d`). This record is documentation only;
its commit does not alter executable or verification inputs. The requirement
remains **PARTIAL** and issue #232 stays open.

## Resumed candidate and slices

The preserved unmerged local candidate `1bc8eeb1bc44c7e3bb400ae2e17a067cf0da7b02`
from `MulattoTech/luna-232-bounded-performance` was resumed on the protected base
as `72bf11742` (window-bounded `JOB_DISCOVERED` and application candidate reads,
with the preserved `docs/evidence/2026-12-27-mj-req-231-analytics-window-bound.json`).
Commit `4f26f097862993fcd2f4c4b499b15e9b2abcb80d` removed the unbounded historical
posting and posting-value-candidate loads in `services/analytics/report.py` by
aggregating source and company-source attribution in SQL, using dialect-safe
JSON string checks and streamed salary-distribution job rows.

Commit `1eae00449cbc57d838de89fe697ab50ea1f2f545` bounded source attribution rows
for adversarial source cardinality: top source/company-source rows are selected
in SQL with label joins and `LIMIT 100`; exact `*_total_count` and `*_truncated`
metadata are returned; `attribution_note` (already displayed by the Analytics
view) discloses truncation; top-row application counts use only bounded top source
ids and the application overlap.

Commit `23a99883669bc59196391682e7a261c5b83da6bd` bounds the response for
adversarial salary metadata cardinality in the same profile analytics report:

- `salary_distribution` is capped to the first 100 sorted currency/period groups.
- Exact `salary_distribution_total_count` and `salary_distribution_truncated`
  metadata are returned.
- When truncated, `attribution_note` (displayed by the existing Analytics view)
  discloses that the first 100 of N salary currency/period groups are shown, so
  no common UI route is changed.
- Job and application daily timelines are already bounded by the validated
  `days` parameter (7..365 entries); salary grouping was the remaining unbounded
  response array in this profile report.

## Failing regressions before fixes

New salary regression:
`tests/unit/test_analytics_report.py::AnalyticsReportTests::test_report_bounds_salary_distribution_rows_for_adversarial_metadata_cardinality`

It seeds 250 unique salary currency/period groups on discovered jobs using the
synthetic cardinality fixture, then expects 100 capped rows, exact total count
251 (including the existing USD group), truncation metadata and disclosure.
Against baseline head `ab3eb663c5e63ffc3281a153f3570a1aefa7777a` it failed with
`AssertionError: 251 != 100` because the response hydrated all 251 groups; after
the fix it passes.

Earlier regressions also remain:
`test_report_bounds_source_attribution_rows_for_adversarial_source_cardinality`
(33,000 global sources plus 150 company sources; baseline `e63b2a27c` failed
with SQLite OperationalError on binding 33,001 source ids; fixed in `1eae00449`),
and `test_report_aggregates_posting_attribution_without_fetching_every_posting`
(pre-`4f26f0978` per-posting SQL row fetch).

## Exact local checks

Workspace interpreter was prepared with the protected
`H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1 -Worktree ... -ExpectedHead ab3eb663c...`
(Python 3.12.10 isolated venv, `pip check` clean).

- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py`
  -> `13 passed, 4 subtests passed in 12.00s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/unit/test_analytics_report.py tests/integration/test_discovery_analytics_156.py tests/integration/test_user_confirmation_api_144.py tests/integration/test_company_source_view_scale_232.py tests/unit/test_mj_req_231_volume_harness.py`
  -> `47 passed, 64 subtests passed in 36.90s`.
- `.venv/Scripts/python.exe -m pytest -q -p no:cacheprovider tests/integration/test_scheduled_router_pipeline_156.py tests/integration/test_scheduled_continuous_pipeline_156.py tests/integration/test_scheduled_two_run_history_pending_156.py tests/integration/test_source_attribution_analytics.py`
  -> `5 passed in 42.53s`.
- `.venv/Scripts/python.exe -m tools.verification.catalogue`, `progress validate`,
  `progress_dashboard --check`, `commit_provenance --commit 23a998836...`,
  `py_compile` and `git diff --check HEAD^ HEAD` -> all PASS.

## Guarded synthetic PostgreSQL scale witnesses

Exact head `4f26f0978` passed the 100,000-posting / 10,000-job / 2,000-application
/ 100-source / 100,007-candidate stated-scale PostgreSQL fixture in 17.98s
(named slot-2; log SHA-256 `e46cbb11...`), while resumed candidate `72bf11742`
failed with the 65,535-parameter limit on the same volumes. Exact head
`1eae00449` passed the same fixture in 26.53s with eight bounded attribution
queries returning at most 100 rows (named slot-1; log SHA-256 `343f5a94...`).
The CI run on `ab3eb663c` passed Repository / policy and docs and CI / required.

The salary head `23a998836...` changes only Python response capping and note/metadata
fields; it introduces no SQL dialect changes beyond the already-witnessed
`1eae00449` statements. A guarded PostgreSQL witness on the final salary head
was NOT_RUN because no fresh admissible named slot (CPU admission below 70)
became available within the wait window. A temporary fixture extension on
intermediate head `c052887ea` that added unique salary metadata to all 10,000
jobs caused the 512MiB disposable container to be OOM-killed; that fixture
extension was reverted, leaving the heavy PostgreSQL test file byte-identical to
the `1eae00449` witness. The salary cap is verified by the focused SQLite
adversarial regression above.

## Remaining gates and limitations

- MJ-REQ-231 / issue #232 remains **PARTIAL**; this is a `Refs #232` slice and
  does not modify canonical acceptance matrices or planning records.
- Source attribution tables and salary distribution are now capped at 100 rows
  per response array with explicit metadata and `attribution_note` disclosure.
  Job/application timelines are bounded by `days`; application row processing
  remains server-side, and other application modes, deep pagination, sustained
  browser/total process memory, sustained or concurrent latency and other
  posting-consuming views remain unproven.
- Timings are local disposable-container observations, not an SLA or benchmark;
  hosted CI, pinned Docker Gitleaks via PR CI, automated DeepSeek first-pass
  review, independent non-author exact-head GO, unresolved-thread, readiness,
  queue/merge and owner decisions remain pending.
- Open PRs #2343 (#460) and #2369 (#300) touch separate campaign-analytics and
  activity paths; no path overlap. PRs #2299, #2269, #2019 and #2205 were
  preserved untouched; common UI routes are unchanged. The merged #2321
  diagnostic guard, #5 persistence pool, production data, settings, secrets,
  external providers and submissions were untouched.
