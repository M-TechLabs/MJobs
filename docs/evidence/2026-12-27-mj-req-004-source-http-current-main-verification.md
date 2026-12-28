# MJ-REQ-004 - current-main source HTTP late-transport verification and early-failure boundary

Requirement MJ-REQ-004 remains PARTIAL (`Refs #5, stays open`). This receipt
records independent verification of the `501d58c97` source and `617ddba89`
evidence handoff against current protected main, plus one distinct local
source-HTTP behavior correction with synthetic normal-caller tests. No real
provider, DNS, TLS, external network, hosted CI, secret scan, PostgreSQL,
Redis, Docker, browser, or external submission was used.

## Exact revisions and protected-main reconciliation

- Current protected main observed: `42c76c42ff0469a53e832cb8c94f4ea4f98941fd`
  (`Merge pull request #2336`). Its five intervening commits changed only
  disjoint acceptance-monitoring, progress, public-containment and legal
  withdrawal paths; none overlap this work.
- Verified source commit: `501d58c9748145758c030ffeb192ce05a1ac0a43`
  (`services/discovery/sources/http_client.py` blob
  `6fc6cbc001f1d0720855c5096c66f12d2666959d`; test blob
  `31312f1ae61aa1babb82183ccf89c897870a8a96`).
- Verified evidence commit: `617ddba8929750b7b01880a81d4bda5e98e04bad`
  (`docs/evidence/2026-12-27-mj-req-004-source-http-late-transport.md` blob
  `a7589a6b684ecc6db19af302f5ea00683341605b`).
- Merge of current protected main into the work branch:
  `7307051cd83a4073242a63faec3d76c2a95ca2fe`. The three files from the prior
  handoff retained their exact blobs; `git diff --stat origin/main..7307051cd`
  reported only those three files.
- New runtime/test commit:
  `d33d49a900e960f2eb145e6c2d4d28f0ce406869` (tree
  `2f0f0fc88e796c45d9f6695e2f2fa6bfa55717a7`). Updated blobs:
  `services/discovery/sources/http_client.py`
  `e1b2f2e45abae2c021853cdb577ff85fc8a91ce3` and
  `tests/unit/test_source_http_late_transport_004.py`
  `478e9a0837030384dfbb6b3c6180b9140c7e0cdf`.
- On the merged base before the new behavior correction, the prior handoff's
  focused 93-test command passed: `93 passed, 7 subtests passed in 7.79s`.
- `python -m tools.verification.commit_provenance --commit 501d58c97`
  passed for the two source files; `--commit 617ddba89` reported no
  source-code changes; `--commit d33d49a90` passed for the two source files;
  `--commit 7307051cd` reported no source-code changes. `git diff --check`
  passed.

## Scoped read-only boundaries

- The inherited fixture `MockClient` late-close watcher issue remains
  read-only under PR #2340. `services/discovery/pipeline.py`,
  `tests/unit/test_mock_http_terminal_exception_after_deadline_004.py` and
  `tests/unit/test_mock_http_watcher_stop_race_004.py` have no diff against
  current protected main and were not edited.
- Held PR #2257 persistence/debug/database/worker paths were not edited; the
  branch diff against protected main contains only the source HTTP client,
  its focused late-transport test file, and evidence/handoff docs.
- The prior `617ddba89` review of the `6e185a6c` watcher-stop witness and its
  inherited late-release finding is preserved unchanged; this work makes no
  new claim about that fixture pipeline.

## Distinct source HTTP behavior corrected

Existing handoff tests proved a late raw non-timeout transport error (for
example `ConnectError`) obeys an expired worker budget or explicit deadline,
preserves a worker stop object's identity, and restores Greenhouse source
health. They did not protect early provider failures from a later slow
worker check, and they did not prove that a healthy next request follows a
late timeout.

In the pre-correction code, `SourceHttpClient` called `request_check()`
unconditionally in the raw `httpx.HTTPError` branch, and called it for any
explicit `absolute_deadline` in the raw `httpx.TimeoutException` branch.
A provider transport error or timeout that arrived while local budget or
deadline remained was therefore replaced by a new `OperationTimedOut` raised
by a slow later check. That misclassified an early provider failure as a
local stop and left Greenhouse source health `NOT_CHECKED` instead of
`FAILED` with failure history.

Correction in `services/discovery/sources/http_client.py`:

- Raw transport errors now invoke the authoritative local check only when
  the worker budget or explicit deadline was already expired at failure
  arrival, or when no client-known deadline exists and the worker stop is the
  only local authority. Cancellation and an already-expired local deadline
  still win with exact stop object identity; an expired budget raises the
  configured budget-exhausted error, and an expired explicit deadline raises
  `SOURCE_TIME_LIMIT`.
- Raw timeout exceptions honor an explicit absolute deadline only when that
  deadline was already expired, so an early provider timeout keeps its exact
  original exception identity.
- Early provider failures are not rewritten by a later slow control read,
  matching the existing timeout-origin contract and preserving provider
  failure health/history.

New focused tests in `tests/unit/test_source_http_late_transport_004.py`
cover:

- each late raw-error local stop type (`OperationCancelled`,
  `OperationTimedOut`, `OperationControlUnavailable`) preserving exact object
  identity;
- an early raw `ConnectError` and an early raw `ConnectTimeout` preserving
  their exact original exception identity despite a later slow check;
- a late raw transport error followed by a healthy next request on the same
  `SourceHttpClient`;
- ordinary native Greenhouse collection through `collect_source`: early
  provider failure retains `SOURCE_NETWORK_ERROR` health/failure history,
  late failure preserves exact `OperationTimedOut` identity, and a later
  ordinary collection succeeds with source health `HEALTHY` and a successful
  observation;
- ordinary Lever collection through `collect_source` preserving exact
  `OperationTimedOut` identity and restored source health.

## Environment and executed verification

- Runtime/test environment: `H:/DEV/MJobs/.venv/Scripts/python.exe`, Python
  3.12.10. The known cached pypdf 7.2.0 wheel body
  `C:/Users/Dylan/AppData/Local/pip/cache/http-v2/b/8/d/f/2/b8df2f202c760afbbc4107c8f3ab9ad8591f78c1e15759276600d116.body`
  was extracted to a process-local temporary directory and placed first on
  `PYTHONPATH` (no installs). All 48 `requirements.txt` pins matched with
  zero mismatches and `pypdf.__version__ == 7.2.0`.
- Red baseline on the merged tree before the source correction:
  `tests/unit/test_source_http_late_transport_004.py` produced
  `3 failed, 11 passed in 2.31s` (gate 23.05 GiB free, 67.5% committed).
  Failures were the early raw `ConnectError` identity case, early raw
  `ConnectTimeout` before explicit deadline case, and native Greenhouse
  early `ConnectError` provider-failure case.
- Post-fix expanded test file:
  `14 passed in 1.88s` (gate 25.72 GiB free, 65.1% committed).
- Focused current-main suite on the tested runtime/test commit tree (gate
  27.15 GiB free, 63.6% committed):

```text
python -m pytest -q \
  tests/unit/test_source_http_late_transport_004.py \
  tests/unit/test_source_http_client.py \
  tests/unit/test_source_http_admission_bounds_004.py \
  tests/unit/test_greenhouse_lever_shared_http_234.py \
  tests/unit/test_greenhouse_cancellation_cleanup.py \
  tests/unit/test_source_http_rate_gate_234.py \
  tests/unit/test_greenhouse_rate_admission.py \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_http_request_timeout_is_capped_by_remaining_worker_budget \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_response_body_deadline_is_capped_by_remaining_worker_budget \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_http_response_wait_observes_worker_cancellation_and_preserves_its_error \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_cancellation_during_source_body_read_preserves_health_and_import_history \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_local_cancellation_outweighs_concurrent_network_failure \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_cancelled_collection_preserves_provider_health_and_failure_history \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_timed_out_collection_preserves_provider_health_and_failure_history \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_lever_worker_budget_timeout_restores_persisted_source_health \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_lever_provider_timeout_retains_persisted_failure_history \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_cancellation_during_rate_wait_prevents_the_next_request \
  tests/integration/test_greenhouse.py::GreenhouseTests::test_sequential_inventory_reuses_and_releases_loopback_connection
118 passed, 39 subtests passed in 7.34s
```

All tests used synthetic in-memory transports and temporary SQLite stores;
no live provider or external network was contacted. Every heavy test command
was preceded by a live gate of at least 8 GiB physical free memory and no
more than 90% committed memory. Only one focused test process ran at a time.

## Remaining gates and held dependencies

- MJ-REQ-004 remains PARTIAL; this is a local scoped source behavior
  advance, not whole-requirement acceptance. `Refs #5`, not `Closes`.
- Hosted CI, secret scan/Gitleaks (NO SCAN GRANT), real transport, native
  PostgreSQL/Redis, Docker fixtures, browser checks, independent non-author
  review, publication and merge remain NOT_RUN.
- The inherited fixture late-close watcher issue in
  `services/discovery/pipeline.py` remains owned by the #2340/pipeline path
  and is intentionally untouched read-only here; #2257 persistence/debug
  paths remain untouched.
- The malformed shared Orca checkpoint ref
  `refs/orca/checkpoints/7fa06f564d559472c2a0e06f/turn-b196689bce2fec165914`
  produced Git maintenance warnings during commits and was left untouched.
