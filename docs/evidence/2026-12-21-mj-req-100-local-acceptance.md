# MJ-REQ-100 local acceptance — 2026-12-21

## Decision

**The local source-grounding guard and combined-letter evidence are verified; issue #101 and MJ-REQ-100 remain OPEN/PARTIAL.** PR #1892 integrated the reviewed generated-employer-context implementation. PR #1897 now includes a deterministic exact-source-quote guard for generated industry, summary and signal fields before persistence, plus the synthetic regression and earlier saved/reopened letter assertions. This is not a full canonical acceptance promotion; the integration owner retains the issue and planning decision.

## Earlier combined-letter validation — source commit `61907c8335b91c46e23ae2d62e9adfb3299eaad3`

- Current-main base before this scoped test: `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`.
- Source commit: `61907c8335b91c46e23ae2d62e9adfb3299eaad3`.
- Branch: `MulattoTech/finish-101-luna`.
- Environment: Windows PowerShell, pinned `H:\DEV\MJobs\.venv`, Python 3.12.10, existing shared `apps/web/node_modules` through a local junction; no dependencies installed.
- The worktree incorporates PR #1892 and its preview/fingerprint fixes. The old `dsh-101-coverletter` worktree and ref remain preserved.

## Earlier combined-letter assertions

- The integrated generated-context flow starts with context pending and excludes it from the letter until the user explicitly reviews and approves the current revision.
- The saved and reopened letter contains the correct company and position, the posting responsibility and required skill, a verified/approved sourced accomplishment, and the AI-generated, source-grounded context with its source URL and identity/review labels.
- The generated context and job snapshot retain matching source and content provenance in immutable document history; pending, unapproved, identity-mismatched and stale context are covered by the adjacent focused tests.
- The deterministic letter template combines only the structured job fields, eligible approved facts and explicitly reviewed company context. This test does not establish live factual accuracy or exercise a live provider.

## Remaining full-acceptance gap

The issue's **"Do not hallucinate company details"** criterion now has a local fail-closed guard for generated employer summaries. Before persistence, each generated industry, summary and key signal must occur as a normalized contiguous quote in the captured source excerpt or the already provenance-checked employer statement. This deliberately proves extractive support, not semantic entailment, and can reject a true paraphrase that is not quoted by the source.

A local synthetic regression now rejects an unsupported Antarctic fusion sentence and signal before any revision is written, rejects missing source evidence, rejects mixed supported/unsupported output, and accepts supported source quotes. The API prompt now asks the provider for contiguous source quotes; deterministic validation remains authoritative. Existing source identity, source snapshot integrity, approval gating and immutable readback checks remain in place. No provider or live external source was called.

This closes the recorded local grounding defect using exact quote support, but it does not promote canonical acceptance: this PR remains draft and MJ-REQ-100 remains PARTIAL. Semantic entailment, deployment/provider execution, live employer validation, hosted checks and integration-owner acceptance remain unproven. Do not infer factual validation beyond the exact source support actually checked, source identity or user approval.

## Earlier broad validation at source commit `61907c8335b91c46e23ae2d62e9adfb3299eaad3`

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

## Grounding guard follow-up — implementation commit `0cb3d7224f0b8efb329ce0ee0dd676f085ec68ff`

The refresh, mounted API, document flow, company-context integration and cover-letter unit suites passed: **38 tests and 11 subtests**. An independent operator reproduced the three affected integration files with **24 passed and 11 subtests**. Catalogue validation, progress validation, dashboard freshness, both planning JSON parses, `git diff --check`, and commit provenance passed. Unsupported Antarctic fusion, mixed supported/unsupported output and missing evidence fail before revision persistence; supported exact source quotes pass. No live provider or employer source was called.

The code commit `0cb3d7224f0b8efb329ce0ee0dd676f085ec68ff` is published on draft PR #1897 with `Refs #101`. CI / required, the disposable Compose gate and the automatic comment-only first pass passed on that code head. Its independent exact-head audit found the implementation and tests sound but held publication evidence/planning because those records still described the earlier pre-guard slice. This document and the PR queue/implementation records are reconciled in the local follow-up commit; that new head requires fresh hosted checks and a fresh independent exact-head audit. PR #1897 remains draft, #101 and MJ-REQ-100 remain OPEN/PARTIAL, and auto-merge is off.

## Planning and integration

PR #1897 is a draft implementation/evidence slice with `Refs #101`; it does not close the issue or promote canonical acceptance. The canonical matrices and requirement index are unchanged. Keep #101 and MJ-REQ-100 OPEN/PARTIAL pending integration-owner adjudication and required protected review.
