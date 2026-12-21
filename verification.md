# Verification notes

## Issue #5 — MJ-REQ-004 browser operation bounds

The 1.0 scope confirmed by the campaign coordinator on 2026-12-20 is native
Windows browser discovery (the primary deployment), plus fail-closed POSIX
behavior. Local verification uses synthetic documents and owned processes;
it does not contact employers or submit applications.

The browser runtime bounds driver initialization and shutdown, polls worker
control, limits each protocol frame before reading its body, and rejects
oversized rendered HTML and JSON-LD inside the renderer before returning those
values through IPC. Windows containment attaches the trusted pinned Playwright
driver to an operation-owned Job before protocol initialization can dispatch a
browser launch. Forced cleanup terminates only this Job and requires retained
Job accounting to report no active processes, plus driver exit. Native tests
cover a stalled driver with a descendant, cancellation identity, a stalled
shutdown with Chromium, and successful recovery using a fresh runtime.

### Accepted platform limitation / post-1.0

POSIX driver exit or process-group exit does not prove that detached Chromium
descendants exited. Forced POSIX cleanup therefore raises
`BROWSER_CLEANUP_UNCONFIRMED`; it never reports complete tree cleanup based on
the root PID or signals a numeric process group that may have been reused.
Normal graceful driver shutdown remains supported. Existing authoritative
worker cancellation/deadline exceptions retain precedence during cleanup.
Full Linux detached-descendant containment requires a separately designed
supervised process/delegated cgroup facility and is outside the confirmed 1.0
scope. No host configuration changes are authorized or made by this slice.

The POSIX classification is tested with deterministic process objects on the
Windows host. Native Ubuntu execution and Linux containment proof are NOT_RUN.

### Other outstanding observations and gates

Installed deployment and live provider observations are NOT_RUN and are not
1.0 blockers under the campaign definition of done. The coordinated opt-in
browser-budget loopback test is skipped unless its Chromium slot is explicitly
enabled; real Chromium synthetic-document and driver lifecycle tests do run.
Hosted CI, publication and fresh independent audit of the final head remain
separate gates. This note does not replace the canonical acceptance ledgers or
claim a merged result.

### Reproduction

From the repository root, using the project Python environment:

```text
python -m pytest -q tests/unit/test_browser_driver_bounds_004.py
python -m pytest -q tests/integration/test_browser_driver_output_bounds_004.py
python -m pytest -q tests/unit/test_browser_operation_bounds_004.py tests/unit/test_browser_semantic_fallback.py tests/unit/test_browser_discovery_page_crash_retry.py tests/unit/test_browser_shared_http_234.py tests/integration/test_browser_semantic_strategy_018.py tests/integration/test_browser_discovery_crash_recovery_161.py tests/unit/test_mock_http_total_deadline_004.py tests/unit/test_source_http_admission_bounds_004.py
python -m pytest -q tests/browser/test_agent_browser_run_budget_403.py
python -m tools.verification.commit_provenance --commit HEAD
git diff --check
```

The coordinator handoff records exact commit, UTC time and observed results.

The real renderer-output test lives in the integration inventory, whose hosted
workflow installs pinned Chromium before collecting all integration test files.
It has no missing-browser skip. The Windows-only unit test that launches
Chromium follows the existing cached-executable availability gate; the remaining
driver/protocol unit tests do not require an installed browser. This keeps the
browser-free hosted unit job usable without dropping renderer-bound assertions.
