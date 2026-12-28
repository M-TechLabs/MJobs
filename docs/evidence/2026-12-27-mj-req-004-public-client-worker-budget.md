# MJ-REQ-004 - Public source client worker-budget closure

Requirement MJ-REQ-004 remains PARTIAL (`Refs #5, stays open`). This receipt
records one disjoint ordinary-caller correction on top of reconciled commits
`6540264b027610493dd05d80a90d68422b047a2f` (tested source/tests) and
`9c52846a1c66f41da47020529e70d4d75c19fcf8` (evidence/handoff). No live network,
provider, DNS, TLS, socket, hosted CI, secret scan, PostgreSQL, Redis, Docker,
browser, or external submission was used.

## Exact revisions and scope

- Branch: `MulattoTech/sweep-1250-5`.
- Reconciled inherited commits: `6540264b0` and `9c52846a1`, merged on
  protected-main base `42c76c42ff0469a53e832cb8c94f4ea4f98941fd`.
- Exact tested runtime/test commit:
  `fb876bed0191f26264b5aa7c5e4069014eeda06d` (tree
  `3b8a83979b32fee9b1786b62e64b7a6d2ec52cba`).
- Updated/added source blobs:
  `services/company_discovery/public_client.py`
  `e6a52e38172b5fac4d32b7cdd6315fb63dc777e0`,
  `services/discovery/sources/http_client.py`
  `460ed8570cce17ddbed7d950dece5c384610ccaf`,
  `tests/unit/test_public_client_worker_budget_004.py`
  `f6c7a13353bc1733aca30422db6eee0f1c33c1d3`.
- Excluded #2340 pipeline paths stayed untouched:
  `git diff --name-only 42c76c42f..fb876bed0 --
  services/discovery/pipeline.py
  tests/unit/test_mock_http_terminal_exception_after_deadline_004.py
  tests/unit/test_mock_http_watcher_stop_race_004.py` is empty. No #2257
  persistence/debug/database/worker path was edited. The canonical acceptance
  matrices/index and prior owners' evidence/handoffs were preserved.

## Verified uncovered ordinary caller and disjoint regression

The uncovered ordinary caller is `PublicCompanyClient`, the public-source HTTP
gateway used by the ordinary TestedRecruits production collection path
(`TestedRecruits(..., transport=None)` -> `PublicCompanyClient` ->
`SourceHttpClient`). It passed `check=transport.check`, a bound method whose
owner did not expose the caller's `remaining_seconds` worker-budget callback,
and its own deadlines/waits did not consult that callback. Consequently the
shared-client worker-budget guard added by `6540264b0` was bypassed on this
path.

Pre-fix synthetic probes on the reconciled tree (temporary read-only commands,
not committed) observed:

```text
remaining_seconds=0.0 public client: DISPATCHED status 200 sockets 1 connects [[('8.8.8.8', 443)]] wire GET /jobs HTTP/1.1
remaining_seconds=4.0 public client: DISPATCHED status 200 socket_timeouts [10.0]
```

The first probe created a real transport/socket wire path and issued a GET
despite an exhausted worker budget; the second used a 10-second request/socket
timeout despite only 4 seconds of worker budget. Both used synthetic fake wire
objects and patched DNS/rate wait, with no external network.

Correction in the tested commit (`3` source/test files):

- `services/company_discovery/public_client.py`: preserve the bound
  `transport.check` identity while conditionally exposing the underlying
  worker `remaining_seconds` callback to `SourceHttpClient`; cap public-client
  capacity/rate/DNS-wait/request deadlines and pinned transport socket/body
  deadlines by remaining worker budget; refuse expired dispatch before DNS and
  preserve the exact worker stop exception when the callback raises.
- `services/discovery/sources/http_client.py`: resolve an owner-exposed
  `remaining_seconds` callback from a bound check method (instance attribute
  only) so the existing shared exhausted-budget, slow-setup recap, timeout and
  body-budget contracts apply without changing check identity.
- `tests/unit/test_public_client_worker_budget_004.py`: new synthetic
  regression coverage for zero-budget `PublicCompanyClient` no-dispatch, exact
  `OperationTimedOut` identity, worker-bounded socket timeouts, slow client
  setup expiry, and the ordinary TestedRecruits production path with no
  resolver/socket dispatch.

## Per-criterion evidence map

| Authoritative criterion | Local slice status | Evidence (exact revision `fb876bed0`) |
| --- | --- | --- |
| Timeouts | Local slice PASS; whole issue PARTIAL | New slow client setup and socket-timeout budget tests; existing source HTTP budget/timeout tests in focused command |
| Captured output | Existing focused behavior PASS; whole issue PARTIAL | Shared source HTTP client, source-adapter and public-client response-cleanup tests |
| Controlled cancellation | Local slice PASS; whole issue PARTIAL | Exact stop identity and post-cancellation tests in new and focused modules; zero-dispatch exhausted budget |
| Retry policy | Existing focused retry/cooldown contract PASS; whole issue PARTIAL | Public-client retry classification, shared source HTTP and adapter suites; no retry after stop/cancel |
| Error classification | Local slice PASS; whole issue PARTIAL | Exact worker stop identity, `FETCH_DEADLINE` mapping for expired public fetch, provider failure identity tests |
| HTTP requests / source collectors / ATS collectors | Local slice PASS via shared client + PublicCompanyClient + TestedRecruits production path; whole issue PARTIAL | New public-client production-path regression; focused 505-test unit command |
| Browser navigation/selectors, AI requests, document parsing, OCR, external processes | NOT_RUN in this slice | Existing canonical receipts unchanged; no new claim |
| Never leave workers permanently blocked on one source | Bounded synthetic public-client budget tests PASS; whole issue PARTIAL | Worker-bounded wait/DNS/socket/body deadlines and slow-setup expiry; #2340 pipeline late-release finding remains read-only excluded |

## Environment and executed verification

- Environment: `H:/DEV/MJobs/.venv/Scripts/python.exe`, Python 3.12.10, with the
  cached pypdf 7.2.0 wheel body extracted into a process-local temporary
  directory and first on `PYTHONPATH` (no installs). All tests used synthetic
  in-memory transports/fake wire objects and temporary SQLite stores; no live
  provider or external network was contacted.
- Live resource gate before the exact-commit focused run: 17.99 GiB physical
  free and 73.4% committed; one focused test process ran at a time.
- On exact tested commit
  `fb876bed0191f26264b5aa7c5e4069014eeda06d`:

```text
python -m pytest -q \
  tests/unit/test_public_client_worker_budget_004.py \
  tests/unit/test_company_public_client_235.py \
  tests/unit/test_public_company_client.py \
  tests/unit/test_public_company_response_cleanup.py \
  tests/unit/test_public_company_retry_classification.py \
  tests/unit/test_testedrecruits_source.py \
  tests/unit/test_source_http_client.py \
  tests/unit/test_source_http_budget_post_cancel_004.py \
  tests/unit/test_source_http_late_transport_004.py \
  tests/unit/test_source_http_admission_bounds_004.py \
  tests/unit/test_greenhouse_lever_shared_http_234.py \
  tests/unit/test_remotive_shared_http_234.py \
  tests/unit/test_wwr_shared_http_234.py \
  tests/unit/test_yubhub_shared_http_234.py \
  tests/unit/test_arbeitnow_shared_http_234.py \
  tests/unit/test_browser_shared_http_234.py \
  tests/unit/test_remoterocketship_shared_http_234.py \
  tests/unit/test_aggregator_bootstrap.py \
  tests/unit/test_application_redirect_ats_hint_57.py \
  tests/unit/test_security_boundary_contract.py
505 passed, 157 subtests passed in 8.29s
```

- `git diff --check` passed; `python -m tools.verification.commit_provenance
  --commit fb876bed0191f26264b5aa7c5e4069014eeda06d` reported
  `PASS: provenance complete for 3 source files`.
- Earlier pre-commit focused runs on the same source tree also passed:
  `290 passed, 60 subtests passed in 6.46s` and
  `215 passed, 97 subtests passed in 2.17s`.

## Remaining gates and held dependencies

- MJ-REQ-004 remains PARTIAL; `Refs #5`, not `Closes`, and no canonical
  acceptance/release claim is made.
- Hosted CI, Gitleaks/secret scan (NO SCAN GRANT), real transport/provider
  checks, native PostgreSQL/Redis/Docker/browser runs, independent non-author
  review, publication, and merge remain NOT_RUN.
- #2340 pipeline late-close watcher remains read-only and excluded; #2257
  persistence/debug paths remain held and untouched. The malformed
  `refs/orca/checkpoints/...` ref warning was left untouched.
