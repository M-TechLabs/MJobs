# MJ-REQ-004 - HTTP worker budgets and post-cancellation regression coverage

Requirement MJ-REQ-004 remains PARTIAL (`Refs #5, stays open`). This receipt
records one local source HTTP budget correction and post-cancellation
regression coverage through the shared client and ordinary source callers.
No real provider, DNS, TLS, external network, hosted CI, secret scan,
PostgreSQL, Redis, Docker, browser, or external submission was used.

## Exact revisions and scope

- Resumed branch: `MulattoTech/sweep-1250-5` at
  `7919b3c218d9658c8b727cfe65adc404a7a60302`, preserving prior commits
  `d33d49a900e960f2eb145e6c2d4d28f0ce406869` and
  `501d58c9748145758c030ffeb192ce05a1ac0a43`.
- Protected-main base observed without fetching:
  `42c76c42ff0469a53e832cb8c94f4ea4f98941fd`.
- Tested runtime/test commit: `6540264b027610493dd05d80a90d68422b047a2f`.
  Updated source blob: `services/discovery/sources/http_client.py`
  `e96948ef13263d0d835f7862c06c2f49d787f8f5`. New test blob:
  `tests/unit/test_source_http_budget_post_cancel_004.py`
  `e55dd4db6c59e32fc6c975fd5206ca55036e5d28`. This evidence and the
  task handoff are added by a docs-only follow-up commit.
- Excluded paths stayed untouched: `git diff --name-only 42c76c42f..6540264b0 --
  services/discovery/pipeline.py tests/unit/test_mock_http_terminal_exception_after_deadline_004.py
  tests/unit/test_mock_http_watcher_stop_race_004.py` is empty (#2340
  pipeline late-close watcher remains read-only); no #2257
  persistence/debug/database/worker path was edited. The branch diff versus
  protected main contains only shared source HTTP client, its two focused
  test modules, and evidence/handoff docs.

## Distinct HTTP budget behavior corrected

Previously, `SourceHttpClient` only tracked an explicit worker-budget deadline
and `budget_limited_timeout` inside the `late_rate_admission` policy branch.
Other policies (including ordinary Remotive, WWR, RemoteOK, USAJobs, YubHub,
Arbeitnow, and default shared clients) could therefore:

- dispatch a provider request when `check.remaining_seconds()` returned zero or
  less without raising a local stop;
- keep a stale pre-setup request timeout after slow client setup instead of
  recapping to the remaining budget;
- classify a late raw timeout/transport error as a provider failure instead of
  the local budget stop when `remaining_seconds()` did not itself raise.

Correction in `services/discovery/sources/http_client.py`:

- All policies now derive a worker budget deadline when the check exposes
  `remaining_seconds`. An exhausted budget before dispatch preserves an
  authoritative local stop identity first, otherwise raises the policy's
  configured budget-exhausted error, and never dispatches.
- Non-late policies recap the request timeout after client/pool setup and
  absolute-deadline capping, matching the late-admission path's budget
  freshness.
- Timeout and HTTP-error handlers for both raw and converted policies now let
  an expired local budget win over a late provider failure while preserving
  early provider failure identity, exact local stop precedence, and the
  configured `budget_exhausted_error` classification.

Observed old-module baseline from `HEAD` before this commit
(`d33d49a90` source loaded read-only from Git object into a temporary process):

```text
old exhausted budget raised= SourceError SOURCE_TIME_LIMIT requests= 1
old raw late failure raised= ConnectError None late
```

The first probe dispatched one request under an exhausted non-late budget; the
second propagated a raw provider error under an expired worker budget instead
of the configured local budget stop.

## Post-cancellation regression coverage added

New tests in `tests/unit/test_source_http_budget_post_cancel_004.py` execute
synthetic normal-caller and shared-client paths:

- exhausted non-late budget across `get_json`, `get_bytes`, and
  `get_bytes_with_content_type` dispatches zero requests, preserves exact
  `OperationTimedOut` identity when the worker check raises, and otherwise
  raises `SOURCE_TIME_LIMIT`;
- non-late raw policy late `ConnectError`/`ConnectTimeout` become the
  configured budget stop with the original exception as cause, while early
  provider failures keep exact exception identity;
- ordinary Remotive `search()` caps request timeouts after slow client setup,
  never dispatches on an exhausted budget, and records stable health;
- a pooled `SourceHttpClient` recovers after body-read cancellation and serves
  a healthy next request; cancellation during provider rate admission
  preserves the reserved pacing slot and the next request succeeds at that
  slot;
- ordinary Remotive pooled `search()` recovers on the same adapter after
  body-read cancellation;
- ordinary Greenhouse `collect_source` cancellation restores prior persisted
  failure metadata (`health_status`, consecutive failures, last error, backoff
  and last attempt) with zero failed observations, then a healthy next
  collection clears failure state and persists one successful observation and
  job;
- ordinary Lever pooled `collect_source` body-read cancellation restores
  source health and then a healthy next collection records success.

## Per-criterion evidence map

| Authoritative criterion | Local slice status | Evidence (exact revision `6540264b0`) |
| --- | --- | --- |
| Timeouts | Local slice PASS; whole issue PARTIAL | Budget pre-dispatch, slow-setup recap, late raw timeout budget tests in `test_source_http_budget_post_cancel_004.py`; Greenhouse/Lever/Remotive budget regressions in focused suite |
| Captured output | Existing behavior PASS in focused suite; whole issue PARTIAL | Byte ceilings, bounded body parsing, stream closure, and payload/status tests in `test_source_http_client.py` and shared HTTP adapter suites |
| Controlled cancellation | Local slice PASS; whole issue PARTIAL | Exact stop identity, pooled/per-request recovery, provider pacing preservation, Greenhouse prior-failure restoration, and Lever/Remotive post-cancellation collections in new test module |
| Retry policy | Existing retry-after/cooldown contract PASS; whole issue PARTIAL | `test_source_http_client.py`, `test_greenhouse_rate_admission.py`, `test_greenhouse_lever_shared_http_234.py` and targeted integration rate/timeout tests; no retry after stop/cancel |
| Error classification | Local slice PASS; whole issue PARTIAL | Early provider failure identity, late budget classification with cause, restored source health/failure history, successful next-observation classification |
| HTTP requests / source collectors / ATS collectors | Local slice PASS via shared client + Greenhouse/Lever/Remotive; whole issue PARTIAL | New 17 tests plus focused 203-test unit suite, 456-test adapter suite, and 14 targeted integration cases |
| Browser navigation/selectors, AI requests, document parsing, OCR, external processes | NOT_RUN in this slice | Existing canonical receipts unchanged; no new claim |
| Never leave workers permanently blocked on one source | Bounded synthetic cancellation/timeout tests PASS; whole issue PARTIAL | Bounded watcher join and stop precedence covered; #2340 pipeline late-release finding remains read-only excluded |

## Environment and executed verification

- Environment: `H:/DEV/MJobs/.venv/Scripts/python.exe`, Python 3.12.10, with
  the cached pypdf 7.2.0 wheel body extracted into a process-local temporary
  directory and placed first on `PYTHONPATH` (no installs). All tests used
  synthetic in-memory transports and temporary SQLite stores; no live provider
  or external network was contacted.
- Live resource gate before each test command was at least 18.43 GiB physical
  free and at most 76.50% committed; one focused test process ran at a time.
- On exact tested commit `6540264b027610493dd05d80a90d68422b047a2f`:

```text
focused unit suite (new budget/post-cancel module plus source HTTP, shared
adapter, Greenhouse/Lever/Remotive/Arbeitnow/WWR/YubHub/Remoterocketship/Browser
shared HTTP and cancellation tests):
203 passed, 42 subtests passed in 5.88s

affected adapter source suite (Arbeitnow, TestedRecruits, USAJobs, YubHub):
456 passed in 4.04s

targeted integration (Greenhouse budget/cancellation/health/rate-wait 11 cases,
Remotive budget/cancellation/error-health 3 cases):
14 passed in 6.05s
```

- `git diff --check` passed; `python -m tools.verification.commit_provenance
  --commit 6540264b027610493dd05d80a90d68422b047a2f` reported
  `PASS: provenance complete for 2 source files`.

## Remaining gates and held dependencies

- MJ-REQ-004 remains PARTIAL; `Refs #5`, not `Closes`. Canonical acceptance
  matrices and planning records are unchanged; no whole-issue acceptance or
  release claim is made.
- Hosted CI, Gitleaks/secret scan (NO SCAN GRANT), real transport/provider
  checks, native PostgreSQL/Redis/Docker/browser runs, independent non-author
  review, publication, and merge remain NOT_RUN.
- Broader external-operation families and database connect/DNS/pre-ping/reset/
  recovery/finalization and synchronous diagnostic filesystem bounds remain
  as recorded unproven gaps in the canonical matrix.
- #2340 pipeline late-close watcher remains read-only and excluded; #2257
  persistence/debug paths remain held and untouched. The malformed
  `refs/orca/checkpoints/...` ref warning was left untouched.
