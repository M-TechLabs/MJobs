# MJ-REQ-018: generic JSON title does not establish feed precedence

Date: 2026-12-20 UTC. Base: a498343fc3e06873d8659590a6db9ac0025d4aa2.

Generic application/json alternates no longer outrank RSS/Atom merely because a title mentions jobs. Explicit application/feed+json remains preferred. Existing job-context filtering, source IDs, source admission and guarded HTML fallback remain unchanged. This intentionally changes the preferred result when both a titled generic JSON endpoint and RSS/Atom are available; both supported sources can still be enrolled. No migration or stored source rewrite is performed.

Baseline reproduction: `python -m pytest -q tests/unit/test_company_job_endpoints.py -k job_title --tb=short` produced two failing subtests (both DOM orders).

Focused verification command:

```text
python -m pytest -q tests/unit/test_company_job_endpoints.py tests/unit/test_company_source_choice_019.py tests/integration/test_mj_req_018_strategy_precedence.py tests/integration/test_public_company_discovery.py --tb=short
```

Working-source result: 60 passed, 32 subtests passed, zero skips. Exact committed-head rerun is recorded in the PR. Tests use synthetic endpoints and temporary SQLite stores. Coverage includes titled and untitled generic JSON ordering, explicit JSON Feed preference, official API preference/refusal, existing source identity preservation, Atom 404 fallback, browser-construction refusal and PR #1332 direct-gone-feed HTML protections. `git diff --check` passed.

NOT_RUN: full CI locally (task prohibits it), live providers, browser/OCR runtime, production deployment, independent review. No employer submissions were enabled. Rollback is a scoped revert.

MJ-REQ-018 remains PARTIAL: complete documented-feed provenance, broader providers, and necessary browser/accessibility/DOM/OCR fallback evidence remain. Coordinator owns canonical acceptance records and follow-up allocation; this change does not promote them. Source scheduler, HTTP transport, matching, web UI and principal-18 adapter files are outside this slice.

## DOM fallback follow-up (2026-12-20 UTC)

The browser semantic parser now respects every nested microdata itemscope. Employer URLs and identifiers no longer make a valid job ambiguous, and an employer title cannot supply a missing job title. The existing JSON-LD-first decision and bounded read-only browser guards remain intact.

Before the fix, both added regression tests failed (2 failed, 9 passed, 7 subtests passed). After the fix, focused semantic, shared HTTP, crash retry/recovery and strategy tests passed: 46 tests and 20 subtests. A real Chromium check with intercepted synthetic documents additionally passed both cases: scoped DOM fallback and JSON-LD precedence. No provider network or application actions occurred.

Commands use H:\DEV\MJobs\.venv\Scripts\python.exe:
- -m pytest -q tests/unit/test_browser_semantic_fallback.py tests/unit/test_browser_shared_http_234.py tests/unit/test_browser_discovery_page_crash_retry.py tests/integration/test_browser_discovery_crash_recovery_161.py tests/integration/test_mj_req_018_strategy_precedence.py --tb=short
- -m pytest -q tests/integration/test_browser_semantic_strategy_018.py --tb=short

Remaining: general documented-feed provenance and an integrated necessary-only OCR stage. No Tesseract command is on PATH, and pytesseract, easyocr and rapidocr_onnxruntime are absent from the pinned venv. At the time of this earlier follow-up, JavaScript-enabled dynamic rendering was not yet implemented; the later browser contract and status correction below supersedes this statement. No OCR runtime was installed, external OCR service called, or source safety setting relaxed. Full issue acceptance remains PARTIAL.

## Provenance and unsupported rendering follow-up (2026-12-20 UTC)

Feed enrollment now persists the declaring page, MIME type and selection basis in COMPANY_SOURCE_DISCOVERED audit history. An integration test reopens the database and reads back the explicit JSON Feed declaration. A title such as Documented Jobs cannot promote generic JSON or assert that endpoint documentation was independently verified. The legacy endpoint-list return shape is retained unless provenance is requested.

An uninterpretable browser page now fails with SOURCE_PAYLOAD_INVALID instead of claiming a healthy complete empty inventory. Baseline regression observed SearchBatch(items=(), complete_inventory=True) for a script-only shell. The historical Chromium refusal check used read-only routing; later evidence below records JavaScript-enabled browser behavior and current guards. This intentionally also refuses plain empty pages without structured evidence; a future explicit empty-inventory contract is needed before such pages can retire known jobs. Existing lifecycle/pacing tests now use valid semantic job cards, retaining their original assertions.

Final focused suite: 101 tests and 55 subtests PASS, zero skips. Includes 3 real Chromium cases, durable declaration readback, existing feed precedence/fallback, HTTP admission, crash recovery, and semantic negative cases. First expanded run had 2 failures in lifecycle fixtures using uninterpretable empty pages; fixture content was corrected without removing assertions, and the repeated suite passed.

Command (pinned project interpreter): -m pytest -q tests/unit/test_browser_semantic_fallback.py tests/unit/test_browser_shared_http_234.py tests/unit/test_browser_discovery_page_crash_retry.py tests/integration/test_browser_discovery_crash_recovery_161.py tests/integration/test_browser_semantic_strategy_018.py tests/unit/test_company_job_endpoints.py tests/unit/test_company_source_choice_019.py tests/integration/test_mj_req_018_strategy_precedence.py tests/integration/test_public_company_discovery.py --tb=short

Remaining acceptance boundaries:
- OCR: BLOCKED_ENVIRONMENT. No installed Tesseract command/pytesseract/easyocr/rapidocr backend. Coordinator explicitly prohibits runtime/model/system-package installation and external OCR services for this campaign.
- Dynamic JavaScript rendering: NOT_IMPLEMENTED at the time of this earlier evidence entry; superseded by the later browser contract and status correction below. This change detects unsupported extraction safely; it does not relax that contract or claim dynamic rendering works.
- Arbitrary documented feed preference: PARTIAL. MIME declaration provenance is durable; separate endpoint documentation verification/admission is not implemented and is explicitly false in the recorded declaration.
- Live provider breadth, full CI locally, independent review, integration and deployment remain NOT_RUN by this worker. Draft PR #1831 remains Refs #19; the issue must remain open. No canonical acceptance matrices changed.

## Current browser contract and status correction (2026-12-20 UTC)

This section supersedes earlier statements in this file that browser collection disables JavaScript, dynamic rendering is not implemented, the issue must remain open, or PR #1831 is still a draft `Refs #19` slice. The source now executes page JavaScript in its isolated browser context so inline code can render structured job data. This does not grant page code source-network access: service workers remain blocked; every browser request is routed; only the one configured same-origin top-level document with its one-use permit reaches the bounded HTTP client; non-document requests and WebSockets are blocked; subframes, redirects and any unpermitted navigation fail closed. Dynamic page output is still subject to the existing structured JSON-LD and explicit microdata parsers and all item, time, byte, page, tenant and origin limits.

The opt-in real Chromium loopback test proves that inline code can create a JSON-LD JobPosting which is collected and persisted, while the existing image fixture does not reach the source server. `test_hostile_inline_route_events_are_blocked_before_source_io` models hostile script attempts as production browser route events: same-origin fetch and XHR are aborted; an iframe and a second main-frame navigation fail closed; a WebSocket is closed with policy code 1008; `_fetch_document` is called only for the initially admitted document. The hostile-inline test exercises synthetic production browser route events rather than executing hostile script; its name reflects that scope. Separate real Chromium evidence covers dynamic extraction.

Focused verification with `H:\DEV\MJobs\.venv\Scripts\python.exe`:

```text
-m pytest -q tests/browser/test_agent_browser_run_budget_403.py::BrowserBudgetQueuedOperationTests::test_hostile_inline_route_events_are_blocked_before_source_io tests/unit/test_browser_discovery_page_crash_retry.py tests/unit/test_browser_semantic_fallback.py tests/integration/test_mj_req_018_strategy_precedence.py --tb=short
41 passed, 20 subtests passed

MJOBS_BROWSER_BUDGET_403_LIVE=1 -m pytest -q tests/browser/test_agent_browser_run_budget_403.py::BrowserBudgetQueuedOperationTests::test_opt_in_real_playwright_default_registry_loopback_discovery --tb=short
1 passed
```

PR #1831 is open and references issue #19; issue #19 remains open. The production JavaScript-enabled browser collection and source precedence behavior are present on base main; this PR diff is limited to tests and evidence, and does not change production behavior or canonical acceptance. No merge, deployment or issue closure is claimed here. The published PR head when this evidence was last refreshed was `32ea4d6e7a52c06a2937cca5cd12d2eb8399c5e8`; this follow-up corrects that reference before publication. OCR runtime availability, independent verification of arbitrary endpoint documentation, and broader live provider availability are live/environment observations for the coordinator-maintained `verification.md`. No local runtime or external OCR was used. No canonical matrix or acceptance status was changed in this follow-up.

Independent local web validation reported by coordinator: build and lint PASS, 475 files; no production web files are part of this PR diff.
