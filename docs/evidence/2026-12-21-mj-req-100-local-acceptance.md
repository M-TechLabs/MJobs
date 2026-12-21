# MJ-REQ-100 local acceptance — 2026-12-21

## Decision

**This focused local test/evidence slice is PASS; issue #101 and MJ-REQ-100 remain OPEN/PARTIAL.** PR #1892 already integrated the reviewed generated-employer-context implementation. This follow-up test proves that one saved, reopened synthetic letter contains the company and position, job responsibilities, required skills, an approved relevant accomplishment, and reviewed source-grounded company context. It is not a full canonical acceptance promotion; the integration owner retains the issue and planning decision.

## Tested source and environment

- Current-main base before this scoped test: `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`.
- Source commit: `61907c8335b91c46e23ae2d62e9adfb3299eaad3`.
- Branch: `MulattoTech/finish-101-luna`.
- Environment: Windows PowerShell, pinned `H:\DEV\MJobs\.venv`, Python 3.12.10, existing shared `apps/web/node_modules` through a local junction; no dependencies installed.
- The worktree incorporates PR #1892 and its preview/fingerprint fixes. The old `dsh-101-coverletter` worktree and ref remain preserved.

## Assertions added

- The integrated generated-context flow starts with context pending and excludes it from the letter until the user explicitly reviews and approves the current revision.
- The saved and reopened letter contains the correct company and position, the posting responsibility and required skill, a verified/approved sourced accomplishment, and the AI-generated, source-grounded context with its source URL and identity/review labels.
- The generated context and job snapshot retain matching source and content provenance in immutable document history; pending, unapproved, identity-mismatched and stale context are covered by the adjacent focused tests.
- The deterministic letter template combines only the structured job fields, eligible approved facts and explicitly reviewed company context. This test does not establish live factual accuracy or exercise a live provider.

## Executed validation

Commands ran from this worktree. The Python and frontend commands used the existing pinned/shared dependencies.

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest -q tests/unit/test_cover_letter.py tests/unit/test_cover_letter_facts_101.py tests/unit/test_cover_letter_preview.py tests/unit/test_application_kit_manifest_465.py tests/integration/test_company_context_documents.py tests/integration/test_company_context.py tests/integration/test_company_context_refresh.py tests/integration/test_company_context_refresh_mount.py tests/integration/test_cover_letter_preview_api.py tests/integration/test_cover_letter_workflow.py tests/integration/test_reviewed_cover_letter_prepare_binding.py tests/integration/test_unique_cover_letter_document_provenance.py tests/integration/test_route_identity_projection_147.py
npm --prefix apps/web test -- --run
npm --prefix apps/web run typecheck
npm --prefix apps/web run build
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest -q tests/browser/test_company_generated_context_connected_391.py tests/browser/test_core_workflow_trial.py tests/browser/test_cover_letter_preview.py
H:\DEV\MJobs\.venv\Scripts\python.exe -m tools.verification.catalogue
H:\DEV\MJobs\.venv\Scripts\python.exe -m tools.verification.progress validate
H:\DEV\MJobs\.venv\Scripts\python.exe -m tools.verification.progress_dashboard --check
H:\DEV\MJobs\.venv\Scripts\python.exe -m tools.verification.commit_provenance --commit HEAD
git diff --check
```

Results: Python focused suite **109 passed, 1 skipped, 67 subtests passed**; frontend **252 test files and 2,663 tests passed**; TypeScript typecheck and Vite production build **PASS**; isolated browser suite **3 passed**; catalogue, progress validation, dashboard freshness, provenance, and diff checks **PASS**. The Python skip is an expected Windows/POSIX-only test. The production build completed with Vite's advisory that the main JavaScript chunk exceeds 500 kB.

## Not exercised

- PostgreSQL/Redis or the full repository test suite.
- Live company pages, real provider credentials, installed deployment, hosted CI or independent review.
- Real employer submissions; external submission remains OFF. Synthetic fixtures and local review-only flows were used.

## Planning and integration

PR #1897 is a draft test/evidence-only slice with `Refs #101`; it does not close the issue or promote canonical acceptance. The canonical matrices, index and dashboard source are unchanged. Keep #101 and MJ-REQ-100 OPEN/PARTIAL pending integration-owner adjudication and required protected review.
