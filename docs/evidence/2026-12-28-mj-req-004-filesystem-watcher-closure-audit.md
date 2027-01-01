# MJ-REQ-004 — remaining filesystem bounds, watcher late-release fix, and closure audit

Issue #5 / MJ-REQ-004 remains **OPEN / PARTIAL**. This receipt records the
closure pass against live protected main, the remaining unproven criteria and
their owned paths, and one disjoint bounded implementation slice on top of
`467b6131b74d1247d3c0bea6b0b9deae3541d88e`.

## Live protected main and merged references

- Verified from `GET /repos/M-TechLabs/MJobs/branches/main`: protected=true,
  head `467b6131b74d1247d3c0bea6b0b9deae3541d88e` (2026-12-28 UTC).
- Tested source commit for this slice:
  `f8d3ec37566e30c4656499f48e03254bdadf652e` (15 source/test files; this
  evidence file is added by a docs-only follow-up commit).
- Recent merged PRs on protected main referencing #5 / MJ-REQ-004:
  - #2257 `b586675894fb1e9bed93c7971d95f37458950c0b` (head
    `bb84b46db685d7f9a88944e1813f7e1815373d87`): database lifecycle and
    debug-capture filesystem bounds. Its known teardown/dispatch defects are
    addressed by open PR #2376 below.
  - #2347 `7a3cfb810dfa60e2c7328bed4dca2db243757e76` (head
    `c2ff65d19ae6eb1feb2cda50e478aa461b4ce53e`): source HTTP and public-client
    worker budgets.
  - #2340 `8a1abcbd7c0914d3c549312a1f6c89209b14e648` (head
    `6ddabe288f5607ca4cbfc9ba169bc292fab0d794`): fixture deadline on late
    transport errors.
  - #1823 `0d8188dd765ecf2feed2f078060f9b0ecc186d1b` (head
    `3d611c9d6480ba1dc806637c261fa647bd7a2299`): shared HTTP admission, fixture
    MockClient request deadlines, browser operation/driver lifecycle, renderer
    output limits, protocol frame limits, and Windows Job-object cleanup.
  - #1597 `c2017a696cdd6e6bfceeabfaa789868aeb60c5b8`: queued OCR CLI admission
    and readback.
  - #1026 `518060e21cf6dd0753ca8d9406f22b3d91eb4f76`: RQ browser/hard-monitor
    timeout cleanup.
  - #662 `b26719e879c629c66fbc3a31d6a2e85c154c4256`: AI provider connection
    establishment bounds.
  - #894 `9a21b98b29809a41771d963cd2d5679cf8c31f9a`: database pool capacity wait
    and worker authority.
  - #942 `c6d499f391a8e092e06892d7fdea25cbfd177e53`, #960
    `4bf76a643d5de991d4c818ebaac3c20dc8ca2499`, #1657
    `bc99eb37efffb05ef4ed4cde596f7ee3cd119260`: extraction/OCR fallback and
    source TLS/TCP cleanup failure identity, and unproven process-cleanup
    refusal.
  - #2250 `853ae690cc3b8ba194609c35fb2f179db52b6041`: reconciliation kept
    MJ-REQ-004 PARTIAL.
  - #2353 matched the issue-term search but bounds source relationship graph
    reporting; #2363 (`e19f61050087e0bfb5bc1f9438164e8da9413428`) is the #136
    witness PR and only routed an inherited PR #2257 test teardown failure to
    #5 ownership; neither adds new #5 proof.
  - Earlier merged #5 references present on main include #738, #739, #743,
    #744, #745, #746, #747, #748, #878, #879, #910, #944, #949, #952, #1027,
    #1065, #1670, #1739, and #2129.

## Acceptance-criterion closure pass on protected main

Live issue text requires every hanging operation to use timeouts, captured
output, controlled cancellation, retry policy and error classification across
HTTP requests, browser navigation, browser selectors, AI requests, document
parsing, OCR, external processes, source collectors and ATS collectors, and
never to leave workers permanently blocked on one source.

Proven slices present on protected main `467b6131`:

| Criterion | Proving code / checks on main |
| --- | --- |
| Timeouts — HTTP / source / public | `services/discovery/sources/http_client.py`, `services/discovery/pipeline.py`, `services/company_discovery/public_client.py`; `tests/unit/test_source_http_client.py`, `tests/unit/test_source_http_admission_bounds_004.py`, `tests/unit/test_source_http_budget_post_cancel_004.py`, `tests/unit/test_source_http_late_transport_004.py`, `tests/unit/test_public_client_worker_budget_004.py`, `tests/unit/test_mock_http_total_deadline_004.py`, `tests/unit/test_mock_http_terminal_exception_after_deadline_004.py`, `tests/integration/test_provider_credential_connection_bounds.py` |
| Timeouts — AI | `tests/unit/test_ai_header_deadline.py`, `tests/unit/test_ai_response_deadline.py`, `tests/unit/test_ai_tls_handshake.py`, `tests/unit/test_ai_connection_establishment.py`, `tests/integration/test_durable_ai_evaluation.py`; evidence `docs/evidence/2026-10-13-provider-header-deadline.json`, `2026-10-14-p0-tls-handshake.json`, `2026-10-07-ai-evaluation-time-budget.json` |
| Timeouts — browser navigation/selectors | `tests/unit/test_browser_driver_bounds_004.py`, `tests/unit/test_browser_operation_bounds_004.py`, `tests/integration/test_browser_driver_output_bounds_004.py`, `verification.md` |
| Timeouts — document parsing / OCR / external processes | `services/career_profile/ocr.py`, `services/applications/form_ocr.py`, `services/career_profile/extraction.py`; `tests/unit/test_resume_ocr.py`, `tests/unit/test_application_form_ocr.py`, `tests/unit/test_profile_ocr_e2e_queued.py`; evidence `2026-10-06-bounded-native-resume-parsing.json`, `2026-10-06-bounded-ocr-diagnostics.json`, `2026-10-07-backup-command-output-bounds.json`, `2026-10-07-compose-recovery-output-bounds.json` |
| Timeouts — database lifecycle | `packages/persistence/bounds.py`, `packages/domain/sync_bounds.py`; `tests/unit/test_database_lifecycle_bounds_004.py`, `tests/integration/test_aggregator_bootstrap_postgres.py`; evidence `docs/evidence/2026-12-28-mj-req-004-postgres-cold-recovery.md` |
| Captured output | bounded backup/compose subprocess receipts above, OCR diagnostic caps, browser protocol frame/HTML/JSON-LD caps in #1823, debug-capture limits in `services/applications/debug_capture.py` and `tests/unit/test_debug_capture_filesystem_bounds_004.py`, HTTP body caps in source/public/AI clients |
| Controlled cancellation | `tests/integration/test_worker_lifecycle.py`, `tests/unit/test_greenhouse_cancellation_cleanup.py`, `tests/unit/test_source_http_client.py`, AI TLS/durable cancellation tests, browser driver cancellation tests, evidence `2026-10-07-live-http-resume-disconnect-cancel.json`, `2026-10-06-native-parser-disconnect-cancellation.json`, `2026-11-05-web-2735b1ba-extraction-control.md` |
| Retry policy | `workers/retries.py`, `services/discovery/sources/retry_after.py`, `services/ai/durable_evaluation.py`; `tests/unit/test_discovery_retry_policy.py`, `tests/unit/test_retry_matrix_sustain_161.py`, `tests/unit/test_browser_discovery_page_crash_retry.py`, `tests/unit/test_source_retry_after.py`, `tests/integration/test_source_retry_after_persistence.py`, `tests/integration/test_structured_operation_failures.py::test_source_categories_keep_existing_retry_policy_and_reopen`, `tests/integration/test_durable_ai_evaluation.py::test_provider_not_sent_checkpoint_is_durable_and_retry_scheduled` |
| Error classification | stable family codes and tests in `services/discovery/sources/errors.py`, `services/data_export.py`, `services/documents/uploads.py`, AI provider/credential tests, database bounds tests, browser bounds tests |
| Workers never permanently blocked | durable worker deadlines/finalization in `workers/operations.py` and `workers/tasks.py`; `tests/integration/test_worker_lifecycle.py`, `2026-12-05-mj-req-004-merged-rq-timeouts-518060e2.md`, plus bounded source/AI/browser/OCR/DB slices above |

## What remains unproven / gated

1. **Open canonical persistence prerequisite PR #2376** (not on protected main):
   exact head `4e5420e5eb5047b8003e2409d9c612761d212c41`, branch
   `MulattoTech/followup-5-db-lifecycle-teardown`, live `CI / required` green
   (run 52348571340), independent non-author exact-head review GO recorded,
   `mergeStateStatus=CLEAN`, `Refs #5`. Until the integration owner admits and
   merges it, PR #2257's connection-ownership/teardown defects remain on
   protected main. Owned paths: `packages/persistence/bounds.py`,
   `packages/domain/sync_bounds.py`, `packages/persistence/store.py`,
   `services/discovery/sources/collect.py`, `services/operations/progress.py`,
   `workers/operations.py`, `tests/unit/test_database_lifecycle_bounds_004.py`.
2. **Canonical acceptance reconciliation** (single-writer): `planning/CAPABILITY_MATRIX.json`
   row `MJ-REQ-004` is still `PARTIAL`; `planning/IMPLEMENTATION_STATE.json`,
   `planning/REQUIREMENT_INDEX.json` and PR queue reconciliation remain with the
   integration/planning owner.
3. **Owner disposition for accepted limitations**: `verification.md` records the
   POSIX detached-descendant browser containment limit as post-1.0 (fail-closed
   `BROWSER_CLEANUP_UNCONFIRMED`), and live provider/ATS observations plus
   installed-network DNS/OS blackholes are NOT_RUN under the Finish Line 1.0
   definition of done; issue #5 has no explicit owner waiver comment for those
   limits.
4. **Native blocking calls**: a native syscall or driver connect blocked in a
   daemon worker cannot be force-killed in-process. Callers are bounded with a
   fixed classification, timed-out resources are condemned, and late artifacts
   are cleaned when the call returns, but the daemon thread itself may remain
   until the kernel/driver returns.
5. **Not every external transport/provider blackhole** is executed live; local
   proof uses synthetic loopback/SQLite/HTTP fixtures and guarded loopback
   PostgreSQL. Live external submission remains OFF.

## This slice (tested source `f8d3ec37566e30c4656499f48e03254bdadf652e`)

- Added `packages/domain/filesystem_bounds.py`: shared daemon pool
  `mjobs-filesystem-bounds` with finite monotonic deadlines, fixed safe
  timeout classification, late-artifact callbacks and bounded cleanup.
- Bounded remaining non-debug-capture synchronous filesystem families:
  - `services/data_export.py`: shared export deadline for root/app/file
    verification and reads, propagated into uploaded-resume reads;
    `EXPORT_TIMEOUT`; `apps/api/data_export.py` maps it to 504
    `DATA_EXPORT_TIMEOUT`.
  - `services/documents/uploads.py`: bounded root admission, original read,
    staging write/fsync, link/chmod and cleanup; `UploadStorageTimeout`
    (`UPLOAD_STORAGE_TIMEOUT` or caller-supplied export code) with late temp
    cleanup.
  - `services/career_profile/ocr.py` and `services/applications/form_ocr.py`:
    bounded temporary directory creation/cleanup, temp PDF/PNG writes and
    raster/TSV reads; `OCR_STORAGE_TIMEOUT` (form OCR failure reason and
    validation set) and bounded warnings for resume OCR.
  - `services/documents/resume_workspace_export.py`: entire render/write/read
    phase bounded with `RESUME_WORKSPACE_EXPORT_TIMEOUT`; API maps it to 504.
- Fixed the documented late fixture watcher release: `MockClient._get` marks
  the request inactive atomically before stopping the watcher, suppresses late
  cancellation side effects, bounds watcher join to two poll intervals, and
  recreates a closed client on the next request; `SourceHttpClient` applies the
  same active-request guard before late watcher close/cancellation effects.

## Executed checks on exact source commit

Environment prepared by `prepare-worker-python.ps1 -Worktree
H:/DEV/Orca/workspaces/MJobs/dsh-2010-closure-5 -ExpectedHead
467b6131b74d1247d3c0bea6b0b9deae3541d88e` (isolated Python 3.12.10, lock-exact
requirements, `pip check` clean).

- Failing-first new regressions before implementation: 7 failed / 1 passed
  (watcher elapsed/close, filesystem timeout/error classification and cleanup).
- `pytest -q -p no:cacheprovider` new 004 modules
  (`test_mock_http_watcher_late_release_004.py`,
  `test_data_export_filesystem_bounds_004.py`,
  `test_resume_upload_filesystem_bounds_004.py`,
  `test_ocr_filesystem_bounds_004.py`,
  `test_resume_workspace_export_bounds_004.py`): **10 passed**.
- HTTP/mock affected group (`test_mock_http_total_deadline_004.py`,
  `test_mock_http_terminal_exception_after_deadline_004.py`,
  `test_source_http_client.py`, `test_source_http_admission_bounds_004.py`,
  `test_source_http_late_transport_004.py`,
  `test_greenhouse_lever_shared_http_234.py`,
  `test_greenhouse_cancellation_cleanup.py`, `test_source_http_rate_gate_234.py`):
  **102 passed, 7 subtests passed**.
- Filesystem/OCR/export affected group (`test_data_export.py`,
  `test_data_export_bounds.py`, `test_resume_ocr.py`,
  `test_application_form_ocr.py`, `test_resume_workspace_export.py`):
  **57 passed, 2 skipped, 70 subtests passed**.
- Upload/data-export integration group (`test_resume_upload_privacy.py`,
  `test_application_upload_integrity.py`, `test_restored_upload_privacy.py`,
  `test_resume_workspace_editor_error_privacy.py`, `test_data_export_flow.py`):
  **39 passed, 18 skipped, 124 subtests passed**.
- Resume workspace/OCR integration group (`test_resume_workspace_api.py`,
  `test_resume_workspace_editor_api.py`, `test_resume_workspace_language_379.py`,
  `test_resume_upload.py`, `test_profile_ocr_e2e_queued.py`): **33 passed, 25
  subtests passed**.
- `python -m tools.verification.catalogue` PASS; `progress validate` PASS;
  `progress_dashboard --check` CURRENT; `python -m tools.ci.check_repository`
  PASS (0 errors); `git diff --check` PASS;
  `python -m tools.verification.commit_provenance --commit HEAD` PASS.
- **NOT_RUN**: PostgreSQL/Docker fixtures, browser/Chromium suites, live
  provider/ATS/network observations, full repository suite, hosted CI (runs in
  PR), and external submission (OFF). Named holds #2299/#2269/#2019/#2205 and
  parked #2249 were untouched; no labels, settings, rulesets, queue, merge or
  rerun action was used.

## Exact-head review repair (source `76c665f689df7910598390a824e508b6db0df5da`)

Independent review comment 8163563599 returned NO-GO on
`add3b4292ce1540cb8837fccd9b3b95bcff3d282` because the new backend form-OCR
reason `OCR_STORAGE_TIMEOUT` was missing from the web parser allow-list and
label map. Without it, the timeout path parsed as a generic error and dropped
completed field metadata.

- Added `OCR_STORAGE_TIMEOUT` to `OCR_FLEXIBLE_REASONS` in
  `apps/web/src/application-form-inspection-client.ts` and the user-facing
  label map in `apps/web/src/application-form-review.tsx` (`OCR storage timed
  out; review the form manually`).
- Added focused regression test
  `apps/web/src/application-form-review-ocr-timeout.test.tsx` covering both
  backend timeout invocation outcomes (`invoked=false` when temporary storage
  creation/write times out before tool launch, `invoked=true` when output
  readback times out). It asserts the parsed snapshot remains `completed` with
  fields preserved, the rendered review shows the timeout label, and the
  generic error state is absent. On `add3b4292` the parser returned
  `{ status: 'error', fields: [] }`, so the test fails before this fix.
- Re-inspected held draft PR #2019 at head
  `8b0b21aa00017b79a66465cfc29b7d2a3b32c442`. The PR file-path intersection is
  only `services/data_export.py`: this PR's bounded-export hunks (around lines
  500-620) and #2019's answer-confidence/approval export hunks (around lines
  674-760 on its older base) are separate regions. A read-only
  `git merge-tree --write-tree --messages HEAD origin/pr-2019-head`
  simulation auto-merged `services/data_export.py` with no conflict; other
  reported conflicts are pre-existing drift from #2019's older base, not
  changes in this PR. #2019 was not modified. Path-level coexistence with the
  held draft still requires the hold owner/integration decision.

Executed on exact repair source
`76c665f689df7910598390a824e508b6db0df5da`:

- `prepare-worker-python.ps1 -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-2010-closure-5 -ExpectedHead 76c665f689df7910598390a824e508b6db0df5da`
  PASS (isolated Python 3.12.10, `pip check` clean).
- Web lockfile environment: `npm ci --no-audit --no-fund` in `apps/web`
  (238 packages from `package-lock.json`).
- Targeted Vitest (`npx vitest run` on the seven form-review test files,
  including `application-form-review-ocr-timeout.test.tsx`): **7 files
  passed, 80 tests passed**.
- Targeted pytest (`.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
  tests/unit/test_ocr_filesystem_bounds_004.py
  tests/unit/test_application_form_ocr.py
  tests/unit/test_data_export_filesystem_bounds_004.py`): **22 passed,
  2 skipped, 64 subtests passed**.
- Validators: `tools.verification.commit_provenance --commit HEAD` PASS (3
  source files); `tools.ci.check_repository` PASS (0 errors);
  `tools.verification.catalogue` PASS; `tools.verification.progress validate`
  PASS; `tools.verification.progress_dashboard --check` CURRENT;
  `git diff --check` PASS.
- **NOT_RUN**: rendered browser screenshots/Chromium (label-string-only
  change in existing provenance markup; no GUI window under task constraint),
  full suite, PostgreSQL/Docker fixtures, live provider/ATS/network, hosted CI
  (runs on the PR head), and external submission (OFF).

Refs #5.

## Second exact-head review repair (source `93b1040f212a28deaad63a34fa834187ff992f4e`)

Independent review comment 8163966097 returned NO-GO on
`b8cc99d5053475ce30a065de16d2bac0c49b7ccc`. The prior web
`OCR_STORAGE_TIMEOUT` blocker and the held #2019 overlap check were accepted;
the new blocker was a fail-closed integrity defect in
`services/documents/uploads.py`: if `save_resume` timed out during `os.chmod`
after `os.link`, a retry could verify and commit the deterministic destination,
and then the first attempt's late `cleanup_late_link` unconditionally unlinked
the committed file, making `read_resume` fail with `UploadIntegrityError`.

- `services/documents/uploads.py`:
  - Added `_remove_uncommitted_destination`, which takes the same serializing
    lock used by `save_resume` (`BEGIN IMMEDIATE` on SQLite, profile row
    `FOR UPDATE` on PostgreSQL), checks for a committed `uploaded_resumes` row
    for the same profile/identifier, verifies the destination still has the
    attempt's recorded link identity, and only then unlinks. If committed
    authority or identity cannot be proven, cleanup fails closed and keeps the
    file.
  - Tracked the destination link identity per attempt before `os.chmod`, so a
    late cleanup only acts when this attempt actually created the link (a timed
    out `os.link` that later hits `FileExistsError` owns nothing to remove).
  - Moved the post-link synchronous failure cleanup to the save call site,
    where the serializing transaction lock is still held; timeout failures
    leave cleanup to the authority-aware late callback.
  - Considered the noted non-blocking `UploadStorageTimeout` HTTP 409
    classification; left the upload API's existing fail-closed 409
    plain-string contract unchanged to avoid widening this repair into an
    API/web response-contract change. Data export continues to map its caller
    `EXPORT_TIMEOUT` to 504 `DATA_EXPORT_TIMEOUT`.
- `tests/unit/test_resume_upload_filesystem_bounds_004.py`: added five
  regressions (file now has seven tests):
  - timeout during `os.chmod` after link, retry commits while chmod is still
    blocked, then release chmod: late cleanup runs but preserves the committed
    destination and `read_resume` succeeds;
  - timeout during `os.link` after the link was created, retry commits, then
    release link: late cleanup preserves the committed destination and
    `read_resume` succeeds;
  - timeout during `os.chmod`, retry commits, then late chmod raises: cleanup
    preserves the committed destination and `read_resume` succeeds;
  - timeout during `os.chmod` with no retry: late cleanup removes the
    uncommitted destination and leaves no metadata row or temp file;
  - synchronous chmod failure without timeout: fails closed with
    `UploadIntegrityError`, removes the uncommitted destination, and leaves no
    metadata row.

Executed on exact source `93b1040f212a28deaad63a34fa834187ff992f4e`:

- `prepare-worker-python.ps1 -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-2010-closure-5
  -ExpectedHead 93b1040f212a28deaad63a34fa834187ff992f4e` PASS (isolated Python
  3.12.10, lock-exact requirements, `pip check` clean).
- Targeted Python unit group (`test_resume_upload_filesystem_bounds_004.py`,
  `test_data_export_filesystem_bounds_004.py`,
  `test_restored_upload_privacy.py`, `test_application_upload_integrity.py`,
  `test_uploaded_resume_comparison.py`, `test_data_export.py`,
  `test_data_export_bounds.py`): **40 passed, 8 skipped, 31 subtests passed**.
- Targeted Python integration group (`test_resume_upload.py`,
  `test_resume_upload_privacy.py`, `test_data_export_flow.py`,
  `test_uploaded_resume_comparison.py`,
  `test_mj_req_134_ordinary_upload_readback.py`): **42 passed, 10 skipped,
  43 subtests passed**.
- Validators on source `93b1040f212a28deaad63a34fa834187ff992f4e`:
  `tools.verification.commit_provenance --commit HEAD` PASS (2 source files);
  `tools.ci.check_repository` PASS (0 errors);
  `tools.verification.catalogue` PASS; `tools.verification.progress validate`
  PASS; `tools.verification.progress_dashboard --check` CURRENT;
  `git diff --check` PASS.
- **NOT_RUN**: full repository suite, PostgreSQL/Docker fixtures,
  browser/Chromium, live provider/ATS/network observations, hosted CI (runs on
  the new PR head), local gitleaks (per safety rule), and external submission
  (OFF). No web source file changed in this repair, so the prior targeted web
  Vitest evidence on unchanged web files was not rerun for this repair.
  Named holds #2299/#2269/#2019/#2205 and parked #2249 were untouched; no
  labels, settings, rulesets, queue, merge, force push or CI rerun was used.

The live protected base remained `467b6131b74d1247d3c0bea6b0b9deae3541d88e`.
The new publication head requires a fresh independent non-author exact-head
review; the prior GO covered only `add3b4292` and `b8cc99d5`.

Refs #5.
