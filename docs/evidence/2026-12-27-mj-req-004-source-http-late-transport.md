# MJ-REQ-004 - watcher-stop review and public source late transport deadline

Requirement MJ-REQ-004 remains PARTIAL. This receipt covers one independent
review of the fixture watcher-stop witness `6e185a6c` and one distinct local
timeout/recovery fix in the shared public source HTTP client. No real
provider, DNS, TLS, external network, hosted CI or secret scan was run.

## Exact revisions and ownership

- Worktree base and protected-main base: `6a56064961b7a39a50ebcb7cf434ea6db9bb5707`.
- Local `origin/main` ref observed during reconciliation:
  `a1540692692110865be4ed6ee2099ddd7c89461b`. It changed no path used here
  (`services/discovery/sources/http_client.py` and the receipt/test paths).
- Tested candidate commit: `501d58c9748145758c030ffeb192ce05a1ac0a43`
  (tree `80e22351fd3d6d3f5a9632e86f1ea24c086a52be`). Source blob
  `6fc6cbc001f1d0720855c5096c66f12d2666959d`; new test blob
  `31312f1ae61aa1babb82183ccf89c897870a8a96`.
- This evidence file is added by a docs-only follow-up commit. The exact
  runtime/test code revision above is `501d58c97`.
- Active Orca peers in this run worked in other isolated worktrees. Their
  visible uncommitted paths were rediscovery integration tests (sweep-1250-57),
  `workers/application_form_review.py` and its tests (sweep-1250-129), and a
  campaign policy test (sweep-1250-459); none overlapped our paths.
- Excluded ready PR #2340 paths: `services/discovery/pipeline.py`,
  `tests/unit/test_mock_http_terminal_exception_after_deadline_004.py`
  (branch head `e345eebe5`). Excluded held PR #2257 paths: the 18
  persistence/debug-capture/database/worker/test paths from head `67fe2d06`
  (including `workers/operations.py`, `packages/persistence/bounds.py`,
  `services/applications/debug_capture.py`). None were modified here.

## Independent review of 6e185a6c watcher stop and late release

- Reviewed commit `6e185a6ceb88164019ea3a1ba26bcbf858a17952`, whose only
  changes are the evidence doc and `tests/unit/test_mock_http_watcher_stop_race_004.py`
  (blob `c19134ae79dc8e2082d0d538cc6277de9ebad8ed`). Its parent tree and the
  current `services/discovery/pipeline.py` are identical.
- Ran that exact test file from the Git object (temporary copy removed
  afterward) with the two existing companion modules at a compliant gate
  (18.13 GiB free, 75.3% committed): 10 passed in 3.78s. The witness correctly
  proves its scoped claim: one synthetic request, watcher cancellation wins
  over the synthetic close transport error with identical exception identity,
  request-local check is cleared, and the watcher exits within the join window.
  Scoped verdict: **GO for the test-only witness as stated**; it does not prove
  real transport, cross-process cancellation, or global operation bounds.
- Residual late-release finding (not covered by that witness, and in the
  excluded #2340 path `services/discovery/pipeline.py`): `MockClient._get`
  only waits `watcher.join(timeout=1)`. A synthetic probe where the watcher's
  `check()` blocks while the response completes produced `first_status 200`
  after 1.06s, `watcher_alive_after_return True`; releasing the watcher made
  its late cancellation close the shared client and the next request failed
  with `RuntimeError: Cannot send a request, as the client has been closed.`
  The probe was external temporary scratch only (not committed). This needs
  the #2340/pipeline owner or a separate later change; it is not certified or
  edited here. `SourceHttpClient` likewise uses a short bounded watcher join;
  this change makes no new watcher-release guarantee.

## Distinct covered gap: late raw transport error after local deadline

- `SourceHttpClient` raw-transport policy is used by the ordinary Greenhouse
  and Lever adapters (`raw_transport_errors=True`, late rate admission and a
  worker budget). Before this change, a late non-timeout `httpx.HTTPError`
  (for example `ConnectError`) bypassed `request_check()` and the worker
  budget check. Through the ordinary `collect_source` native Greenhouse
  posting path, a synthetic late `ConnectError` was misclassified as
  `SOURCE_NETWORK_ERROR`, marked the configured source FAILED with backoff,
  and recorded a failed observation instead of preserving the local
  `OperationTimedOut` authority and prior source health.
- Fix in `services/discovery/sources/http_client.py`: raw transport errors now
  run the request check before propagating; cancellation identity and explicit
  absolute deadlines win, and an expired worker budget raises the configured
  budget-exhausted error. Early provider transport errors still propagate as
  provider failures, and non-raw policy behavior is unchanged.
- Red baseline on the pre-fix tree: the new suite's first test failed with
  `SourceError: SOURCE_NETWORK_ERROR` (1 failed in 2.45s; gate 30.42 GiB
  free, 61.9% committed). Post-fix new suite: 4 passed in 1.57s (gate 18.71
  GiB free, 74.6% committed).
- Exact-commit validation on `501d58c9748145758c030ffeb192ce05a1ac0a43`
  (gate 23.59 GiB free, 69.8% committed):

```text
python -m pytest -q tests/unit/test_source_http_late_transport_004.py tests/unit/test_source_http_client.py tests/unit/test_source_http_admission_bounds_004.py tests/unit/test_greenhouse_lever_shared_http_234.py tests/unit/test_greenhouse_cancellation_cleanup.py tests/unit/test_source_http_rate_gate_234.py tests/integration/test_greenhouse.py::GreenhouseTests::test_http_request_timeout_is_capped_by_remaining_worker_budget tests/integration/test_greenhouse.py::GreenhouseTests::test_response_body_deadline_is_capped_by_remaining_worker_budget tests/integration/test_greenhouse.py::GreenhouseTests::test_http_response_wait_observes_worker_cancellation_and_preserves_its_error tests/integration/test_greenhouse.py::GreenhouseTests::test_cancellation_during_source_body_read_preserves_health_and_import_history tests/integration/test_greenhouse.py::GreenhouseTests::test_local_cancellation_outweighs_concurrent_network_failure tests/integration/test_greenhouse.py::GreenhouseTests::test_cancelled_collection_preserves_provider_health_and_failure_history tests/integration/test_greenhouse.py::GreenhouseTests::test_timed_out_collection_preserves_provider_health_and_failure_history tests/integration/test_greenhouse.py::GreenhouseTests::test_lever_worker_budget_timeout_restores_persisted_source_health tests/integration/test_greenhouse.py::GreenhouseTests::test_lever_provider_timeout_retains_persisted_failure_history tests/integration/test_greenhouse.py::GreenhouseTests::test_cancellation_during_rate_wait_prevents_the_next_request tests/integration/test_greenhouse.py::GreenhouseTests::test_sequential_inventory_reuses_and_releases_loopback_connection
93 passed, 7 subtests passed in 7.85s
```

- `python -m tools.verification.commit_provenance --commit 501d58c97`
  reported `PASS: provenance complete for 2 source files`.
- The new tests use only synthetic in-memory transports and a temporary
  SQLite store; no job/provider/application submission or network is used.
  They cover: ordinary `collect_source` native Greenhouse late error keeping
  `OperationTimedOut` and restored source health with zero failed
  observations; an early error staying a provider failure with source health
  and backoff; raw absolute-deadline late error becoming `SOURCE_TIME_LIMIT`;
  and exact worker-stop identity preservation.

## Remaining gates and held dependencies

- MJ-REQ-004 stays PARTIAL; `Refs #5`, not `Closes`. Full acceptance still
  requires the other operation families, real transport where separately
  authorized, #2257 persistence/debug filesystem bounds (held) and #2340 late
  fixture transport handling (ready, excluded here), plus integrated exact-head
  review and required hosted checks. Hosted CI, secret scan/Gitleaks, real
  PostgreSQL/Redis/Docker/browser runs and full suites were NOT_RUN; NO SCAN
  GRANT. No remote writes, pushes, PR/issue changes, launches, settings,
  credentials, providers, deletions or external submissions occurred.
