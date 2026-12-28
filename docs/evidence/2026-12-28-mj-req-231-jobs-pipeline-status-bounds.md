# MJ-REQ-231 / issue #232: bounded `/jobs` application pipeline status reads (PARTIAL)

Refs #232. This record is documentation only and does not change canonical
acceptance matrices or requirement statuses. The exact executable and test
source tested by this record is
`d45365f6a49648e7265681c212290d53b91ff6c4` in canonical PR #2380
(`MulattoTech/dsh-0620-232-finish`; exclusive author worktree
`H:/DEV/Orca/workspaces/MJobs/dsh-1205-172-finish`, local branch
`MulattoTech/dsh-1205-172-finish`, task `task_f4a29d0ab518`, dispatch
`ctx_fcabef56ad12`). Protected live main is
`467b6131b74d1247d3c0bea6b0b9deae3541d88e`; the clean merge projection of this
head onto live main was verified with `git merge-tree --write-tree` exit 0
(tree `342615da5162e6d1318f0070f8cd72b697e2f4b0`). MJ-REQ-231 and issue #232
remain OPEN/PARTIAL; the PR body keeps `Refs #232` and does not close the issue.

## Gap addressed

On the previous head `de0d45c6133e005be2c7f1a2ee2b4315edc65690`, the ordinary
`/jobs` facet `application_pipeline_status` in `packages/persistence/store.py`
`Store.jobs` read every application row for the profile in one unbounded
SELECT and then read every `APPLICATION_PIPELINE_STATUS` audit event in
900-entity batches without `LIMIT`. The closure pass at
`467b6131b74d1247d3c0bea6b0b9deae3541d88e` reproduced one unbounded
`applications` SELECT plus 901/201-bind audit queries with 1,100 applications.
The old loop also reused the name `offset` for its audit batches, overwriting
the caller's pagination `offset` once more than 900 applications existed.

`Store.jobs` now reads the profile's applications in 500-row `id`-keyset
batches (each query has `LIMIT`) and resolves the latest
`APPLICATION_PIPELINE_STATUS` event per application hash in SQL with
`row_number() OVER (PARTITION BY entity_id ORDER BY ...)`. Sequence ordering
uses a JSON-type-guarded numeric expression (strings, booleans, missing and
non-numeric values sort as 0, as before), followed by coalesced timestamp and
event id descending; PostgreSQL tie-breakers use `COLLATE "C"` for code-point
ordering. A JSON-object guard returns null status for non-dict payloads;
unrecognized latest statuses remain excluded from tracked jobs and included in
`NOT_TRACKED`. Every batch returns at most 500 application or ranked-event
rows with at most 501 bind values, and the existing job-id SQL predicate still
applies before `LIMIT`/`OFFSET`. The caller's `offset` is preserved.

## Failing-first regressions

- `tests/integration/test_application_pipeline_search_filter.py::ApplicationPipelineSearchFilterApiTests::test_status_filter_reads_scale_applications_and_audit_events_in_bounded_batches`
  seeds 1,100 profile applications, jobs, routes and status audit events
  (including an earlier-timestamp higher-sequence latest status, an
  unrecognized latest status and a non-dict payload) and queries `READY`
  (`limit=40`), a second `READY` page (`offset=40`) and `NOT_TRACKED`
  (`limit=5`). On unfixed parent `de0d45c61`, it failed with
  `AssertionError: Lists differ: ['Pipeline Scale Role 0903', ...] != ['Pipeline Scale Role 0003', ...]`
  and an empty `NOT_TRACKED` page, exposing the >900-application `offset`
  shadowing and unbounded reads. On the fixed head it passes exact titles and
  caller offset; every captured SELECT returns at most 500 rows, every
  application SELECT contains `LIMIT`, at least three application batches run,
  and no statement binds more than 600 parameters.
- `tests/integration/test_application_pipeline_search_filter.py::ApplicationPipelineSearchFilterApiTests::test_status_filter_preserves_latest_event_ordering_and_malformed_payloads`
  covers higher-sequence/earlier-timestamp selection, string/boolean sequence
  fallback to 0, float sequences, invalid latest statuses, and non-dict
  payloads; it passes on both the old and fixed behavior.
- `tests/integration/test_application_pipeline_search_filter_postgres.py`
  runs the same 1,100-application bounded-read scenario plus caller offset on
  disposable PostgreSQL whenever `MJOBS_TEST_POSTGRES_URL` is set, and is
  skipped locally without that disposable database.

## Exact local checks on d45365f6a

- `prepare-worker-python.ps1 -Worktree ... -ExpectedHead de0d45c61...` -> PASS
  (`pip check`: no broken requirements; Python 3.12.10 isolated `.venv`).
- `py_compile` on `packages/persistence/store.py`,
  `tests/integration/test_application_pipeline_search_filter.py` and
  `tests/integration/test_application_pipeline_search_filter_postgres.py` ->
  exit 0.
- Targeted SQLite suite:
  `tests/integration/test_application_pipeline_search_filter.py tests/integration/test_application_pipeline_search_filter_postgres.py tests/integration/test_jobs_pagination_stability.py tests/unit/test_job_filters.py`
  -> `19 passed, 1 skipped, 27 subtests passed in 28.89s` (the skip is the
  PostgreSQL module without `MJOBS_TEST_POSTGRES_URL`).
- Validators: `tools.verification.catalogue` PASS;
  `tools.verification.progress validate` PASS;
  `tools.verification.progress_dashboard --check` CURRENT;
  `tools.ownership_index --check` current; `tools.ci.check_repository` PASS
  (0 errors); `git diff --check` PASS;
  `tools.verification.commit_provenance --commit HEAD` PASS (3 source files).

## Guarded PostgreSQL check

Under a fresh named campaign `slot-2` lease (owner
`DeepSeek Harness worker task_f4a29d0ab518`, dispatch `ctx_fcabef56ad12`,
claimed 2026-12-28T20:45:12Z at CPU samples 59/44/55, 19.78 GiB free RAM and
74% committed; released 2026-12-28T20:46:19Z with `test_exit=0` and
`audit_exit=0`), the exact code head `d45365f6a49648e7265681c212290d53b91ff6c4`
ran the guarded disposable PostgreSQL test. An initial guarded invocation on
that lease was refused before creating a container because another owner's
fixture was running under the first `--max-fixtures 1` limit; no fixture was
created or retained by that attempt. After a resource recheck (12.11 GiB free,
81% committed, both within the slot and >8 GiB safety floor) the lease recorded
`--max-fixtures 2` global including the other owner's fixture, and:

```text
.venv/Scripts/python.exe -m tools.dev_fixture_guard run --profile postgres --ttl-minutes 10 --max-fixtures 2 -- .venv/Scripts/python.exe -m pytest -q -s -p no:cacheprovider tests/integration/test_application_pipeline_search_filter_postgres.py --tb=short
```

Result: `1 passed in 4.52s`; `pipeline-status-postgres: ready=40 elapsed=0.3622s application_queries=12 audit_queries=9 max_rows=500`
(the 12 `from applications` statements are 9 profile batch reads plus 3
bounded main job pages). Disposable container `mjobs-fixture-228be2da88eb` was
disposed by `tools.dev_fixture_guard`; audit exit 0 retained only the other
owner's pre-existing fixture. Raw log:
`H:/DEV/MJobs-campaign/handoffs/issue232-pipeline-status-pg-20261228.log`
SHA-256 `5517306661698B3B6702A539EC196CD3E0D2F2083EB0E0A8AB9C8A42D632DF92`.
The other owner's fixture, slot and files were not touched.

## Criterion accounting and remaining limits

The `/jobs` `application_pipeline_status` application/audit unbounded-read gap
is addressed in this PR for the tested head, but the proofs are not yet on
protected main because PR #2380 is unmerged. Remaining gaps and gates are
unchanged: other posting-consuming views and `/jobs` filters, deeper pagination
and concurrency, sustained browser/total-process memory, and the qualitative
latency criterion (owner decision; no numeric oracle/p95/p99) remain unproven;
datasets above 10,000 in-window applications still use disclosed bounded
newest samples for confirmation count/attribution; `/analytics/source-attribution`
remains bounded to 5,000 stable jobs / 50,000 candidates / 100 sources / 20 tied
labels; `_legacy_tracking_status_present` in `services/analytics/report.py`
remains a disclosed residual bounded-result query that can scan matching audit
rows. Named holds #2299/#2269/#2019/#2205/#2249 and other open PRs were not
modified. A fresh independent non-author exact-head review is required for new
heads after `de0d45c61`; hosted **CI / required**, queue admission/merge and
owner acceptance remain pending. External submission stays OFF.
