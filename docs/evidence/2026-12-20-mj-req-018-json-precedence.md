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

Remaining: general documented-feed provenance and an integrated necessary-only OCR stage. No Tesseract command is on PATH, and pytesseract, easyocr and rapidocr_onnxruntime are absent from the pinned venv. Existing browser collection deliberately disables JavaScript; arbitrary dynamic rendering is not demonstrated by these tests. No OCR runtime was installed, external OCR service called, or source safety setting relaxed. Full issue acceptance remains PARTIAL.
