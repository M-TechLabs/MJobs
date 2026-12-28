# MJ-REQ-290 (#291) implementation phase readback

- Claim scope: `IMPLEMENTATION_PHASE_READBACK_NOT_CANONICAL_ACCEPTANCE`
- Requirement / issue: `MJ-REQ-290` / #291 (stays open)
- Tested source commit: `aa2648bb0010b0bcedb47dfa2cfc3d6a60916046`
- Tested source tree: `15e9e31b363774a84e325fadc4739007870cd60b`
- Recorded at (UTC): `2026-12-28T00:21:02Z`
- Specification: `docs/spec/areas/delivery_control.md`
- Environment: Microsoft Windows NT 10.0.26300.0; free physical 20.88 GiB; committed 65.46% at `2026-12-28T00:21:02Z`

> Readback only: this is not canonical acceptance, independent review, closure authorization, merge approval or publication. Canonical planning matrices are not modified. PASS requires a locally executed check on the readback source; recorded or source-only evidence cannot be PASS.

## Summary

- Phases: 23; criteria: 144
- Criteria: PASS=20, PARTIAL=94, NOT_RUN=3, BLOCKED=27
- Phase dispositions: PASS=2, PARTIAL=13, NOT_RUN=1, BLOCKED=7

## Open dependencies

| Issue | Requirement | State | Affects |
| --- | --- | --- | --- |
| #172 | MJ-REQ-171 | OPEN | Phase N persistent browser profiles (persistent sign-in and Windows profile readmission) |
| #110 | MJ-REQ-109 | OPEN | Phase K AI, Phase L document generation, Phase M answer bank (downstream consumer wiring and inference for all seven AI task categories) |
| #156 | MJ-REQ-155 | OPEN | Phase F scheduler, Phase T mock end-to-end testing (continuous form fill, validation, confirmation and tracking flow) |
| #173 | MJ-REQ-172 | OPEN | Phase C authentication/authorization item (remote auth, Cloudflare Access, HTTPS/edge TLS and session-cookie evidence) |

## Protected receipts

| Evidence ID | Path | SHA-256 |
| --- | --- | --- |
| MJ-REQ-290-PROTECTED-MERGE-GROUP-RECEIPT-20261226 | `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | `e97c60e10171101780cfc44db39318cea5038ac9a6874eb7c5c5029070f1402f` |

## Executed checks

| Command | Result |
| --- | --- |
| `git status --porcelain=v1 --untracked-files=all` | clean at merged readback baseline before public-API proof edits |
| `python -m tools.verification.catalogue` | PASS |
| `python -m tools.verification.progress validate` | PASS |
| `python -m tools.verification.progress_dashboard --check` | CURRENT |
| `python -m tools.ci.check_repository` | PASS (0 errors) |
| `python -m tools.verification.implementation_phase_readback --check` | PASS (23 phases, 144 criteria; PASS=20 PARTIAL=94 NOT_RUN=3 BLOCKED=27); protected receipt byte-bound; --require-complete exits 2 |
| `python -m unittest tests.unit.test_implementation_phase_readback` | 13 tests passed; normal-caller CLI fixtures, protected receipt binding and checked-in ledger/document match |
| `python -m pytest -q tests/integration/test_phase_t_public_api_readback_291.py` | 1 passed; mounted public HTTP API normal caller proof for Phase T mock discovery/company/ATS/enumeration/dedupe/scoring/document preparation |
| `python -m pytest -q tests/integration/test_e2e_acceptance_workflow_slice.py` | 4 passed; direct-service fixture slice retained as supporting evidence |
| `bounded final-audit scan over 1045 tracked source files` | 0 TODO, 0 FIXME, 0 debug calls; 9 NotImplementedError matches (5 raise sites in tools/dev/local_ci.py); 249 bare pass lines/125 files; 102 placeholder-token matches/47 files; 15 secret-regex matches/6 files reviewed non-secret; 190 swallowed-exception matches/95 files |

## Phases

### Phase A - SAFE BASELINE (PASS)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| repository | PASS | LOCAL_EXECUTED | `README.md`, `docs/REPO_MAP.md`, `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| existing architecture | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `docs/decisions/0002-first-vertical-spine.md`, `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| Git state | PASS | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| dependencies | PASS | LOCAL_EXECUTED | `requirements.txt`, `apps/web/package.json`, `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| Docker | PASS | LOCAL_EXECUTED | `compose.yml`, `infra/docker/Dockerfile`, `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| database | PASS | LOCAL_EXECUTED | `packages/persistence/models.py`, `migrations`, `docs/ARCHITECTURE.md` | - |
| frontend | PASS | LOCAL_EXECUTED | `apps/web/src`, `apps/web/package.json` | - |
| backend | PASS | LOCAL_EXECUTED | `apps/api/main.py`, `docs/ARCHITECTURE.md` | - |
| tests | PASS | LOCAL_EXECUTED | `tests/unit`, `tests/integration`, `tests/browser` | - |
| available host resources | PASS | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |

### Phase B - ARCHITECTURE REVIEW (PASS)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| source boundary | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `services/discovery/sources/contract.py`, `services/company_discovery/public_client.py` | - |
| persistence | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `packages/persistence/models.py`, `migrations` | - |
| task queue | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `workers/dispatch.py`, `workers/operations.py`, `workers/tasks.py` | - |
| frontend/backend boundary | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `apps/api/main.py`, `apps/web/src` | - |
| document system | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `services/documents` | - |
| browser system | PASS | LOCAL_EXECUTED | `docs/ARCHITECTURE.md`, `services/applications/browser_profiles.py`, `services/applications/browser_process.py` | - |

### Phase C - CORE PLATFORM (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| FastAPI/backend | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/main.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| frontend | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src`, `apps/web/package.json` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| PostgreSQL | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `packages/persistence/models.py`, `migrations` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| migrations | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `migrations`, `packages/persistence/models.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| Redis/task system | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `workers/dispatch.py`, `workers/operations.py`, `workers/tasks.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| settings | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/main.py`, `services/settings_transfer.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| health | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/runtime_routes.py`, `services/runtime_health.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| authentication if appropriate | BLOCKED | RECORDED_EVIDENCE | `apps/api/main.py`, `docs/security/web_request_boundary.md`, `docs/ARCHITECTURE.md`, `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json` | Remote authentication/authorization including Cloudflare Access policy decisions, deployed-host HTTPS/edge-TLS and session-cookie attribute evidence remain unproven (#173); local host/origin guards are not native user authentication.; blocked_by: #173 |
| Docker Compose | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `compose.yml`, `infra/docker/Dockerfile` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase D - CAREER PROFILE & DOCUMENT IMPORT (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| career profile | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/career_profile/profile_access.py`, `packages/persistence/profile_records.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| resume upload | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/uploads.py`, `services/documents/archive_store.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| resume extraction | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/career_profile/extraction.py`, `services/career_profile/durable_extraction.py`, `services/career_profile/parser_worker.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| career facts | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `packages/persistence/profile_records.py`, `packages/persistence/models.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| document storage | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/archive_store.py`, `services/documents/artifacts.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase E - NORMALIZED JOB MODEL (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| companies | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `packages/persistence/models.py`, `services/company_discovery/domains.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| global sources | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/sources/registry.py`, `services/discovery/sources/collect.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| canonical jobs | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `packages/persistence/models.py`, `services/dedupe/ingestion_identity.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| job postings | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `packages/persistence/models.py`, `services/dedupe/source_values.py`, `services/discovery/feed_items.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| application routes | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/routes.py`, `services/dedupe/route_trust.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| search profiles | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/search_profiles.py`, `apps/web/src/saved-searches-panel.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| filters | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/jobs_query_policy.py`, `services/discovery/negative_filters.py`, `services/discovery/search_semantics.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase F - GLOBAL SOURCE FRAMEWORK (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| adapter interface | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/sources/contract.py`, `services/discovery/sources/registry.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| central HTTP client | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/sources/http_client.py`, `services/discovery/sources/http_transport.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| scheduler | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/scheduler.py`, `services/discovery/pipeline_execution.py` | Scheduler source and recorded evidence exist, but continuous-pipeline form fill, validation, confirmation and tracking in one flow and sustained/live continuous operation remain unproven (#156).; blocked_by: #156 |
| source health | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/discovery/lifecycle.py`, `services/discovery/source_collection_receipts.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| raw storage | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `packages/persistence/models.py`, `migrations`, `services/discovery/source_collection_receipts.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase G - COMPANY DISCOVERY (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| company identity | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/domains.py`, `services/company_discovery/public_resolution.py`, `services/company_discovery/employer_statement.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| company aliases | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/aliases.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| domains | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/domains.py`, `services/company_discovery/domain_acquisition.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| career-page discovery | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/career_pages.py`, `services/company_discovery/flywheel.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| ATS detector | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/ats_detection/detector.py`, `services/ats_detection/observations.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| ATS tenant model | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/ats_enrollment.py`, `services/company_discovery/ats_provider_contracts.py`, `packages/persistence/models.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| CompanyJobSource | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/sources.py`, `services/company_discovery/flywheel.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| source enrollment | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/ats_enrollment.py`, `services/company_discovery/source_priority.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| company-source scheduler | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/monitoring.py`, `services/company_discovery/triggers.py`, `services/company_discovery/queue_status.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase H - DEDUPLICATION (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| strong-ID dedupe | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/ingestion_identity.py`, `services/dedupe/signals.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| company matching | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/signals.py`, `services/dedupe/policy.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| title normalization | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/normalization/jobs.py`, `services/dedupe/signals.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| description similarity | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/policy.py`, `services/dedupe/signals.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| duplicate confidence | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/policy.py`, `services/dedupe/reviews.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| canonical merge | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/ingestion_identity.py`, `services/dedupe/source_values.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| source preservation | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/source_values.py`, `services/dedupe/ingestion_identity.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| application-route dedupe | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/dedupe/routes.py`, `services/dedupe/route_trust.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase I - SEARCH UI (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| Jobs | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src`, `apps/web/src/job-card.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| filters | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src/jobs-filters.tsx`, `apps/web/src/job-source-filter.tsx`, `services/discovery/jobs_query_policy.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| sorting | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src/jobs-filters.tsx`, `services/discovery/jobs_query_policy.py`, `services/discovery/search_semantics.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| job detail | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src/job-detail-facts.tsx`, `apps/web/src/job-decision-brief.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| source list | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src/company-sources.tsx`, `apps/web/src/job-source-filter.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| company detail | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src/company-intelligence-workspace.tsx`, `apps/web/src/company-discovery.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| saved searches | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/src/saved-searches-panel.tsx`, `services/discovery/search_profiles.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase J - MATCHING (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| skill extraction | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/matching/skill_evidence.py`, `services/discovery/skill_taxonomy.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| requirement classification | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/matching/requirement_strength.py`, `services/discovery/requirement_parsers.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| deterministic score | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/matching/engine.py`, `services/matching/profile_scoring.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| match explanation | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/matching/explainable_breakdown.py`, `services/discovery/matching.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| priority score | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/matching/application_priority.py`, `services/matching/preference_scoring.py`, `services/discovery/application_priority.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase K - AI (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| provider abstraction | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/ai/providers/openai.py`, `services/ai/providers/openai_compatible.py`, `services/ai/providers/transport.py` | Phase K AI capability depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably REQUIREMENT_EXTRACTION, COVER_LETTERS and FREE_FORM_ANSWERS have no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| structured outputs | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/ai/structured_output.py`, `services/ai/durable_evaluation.py` | Phase K AI capability depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably REQUIREMENT_EXTRACTION, COVER_LETTERS and FREE_FORM_ANSWERS have no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| AI enrichment | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/ai/consumer.py`, `services/ai/tasks.py` | Phase K AI capability depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably REQUIREMENT_EXTRACTION, COVER_LETTERS and FREE_FORM_ANSWERS have no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| cost controls | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/ai/cost_controls.py`, `services/ai/telemetry.py`, `services/ai/usage_receipt.py` | Phase K AI capability depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably REQUIREMENT_EXTRACTION, COVER_LETTERS and FREE_FORM_ANSWERS have no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |

### Phase L - DOCUMENT GENERATION (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| tailored resume | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/tailor.py`, `services/documents/generate.py`, `services/documents/ai_resume.py` | Document-generation phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably COVER_LETTERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| factual validation | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/validation.py`, `services/documents/reviewed_cover_letter.py` | Document-generation phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably COVER_LETTERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| DOCX/PDF | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/render.py`, `services/documents/templates.py`, `services/documents/resume_templates.py` | Document-generation phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably COVER_LETTERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| cover letters | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/cover_letter.py`, `services/documents/ai_cover_letter.py`, `services/documents/cover_letter_preview.py` | Document-generation phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably COVER_LETTERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| versioning | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/history.py`, `services/documents/artifacts.py`, `services/documents/resume_workspace.py` | Document-generation phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably COVER_LETTERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| diff | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/documents/comparison.py`, `services/documents/durable_comparison.py`, `services/documents/alignment_preview.py` | Document-generation phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably COVER_LETTERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |

### Phase M - ANSWER BANK (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| approved answers | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/answers/review.py`, `services/documents/answers.py` | Answer-bank phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably FREE_FORM_ANSWERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| question normalization | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/application_answer_matching.py`, `apps/web/src/answer-matching.ts` | Answer-bank phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably FREE_FORM_ANSWERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| semantic matching | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/application_answer_matching.py`, `apps/web/src/answer-matching.ts` | Answer-bank phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably FREE_FORM_ANSWERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| confidence | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/answers/review.py`, `apps/web/src/answer-matching.ts` | Answer-bank phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably FREE_FORM_ANSWERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |
| sensitive policies | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/answers/question_sensitivity.py`, `services/answers/explicit_value_policy.py`, `services/answers/legal_question_patterns.py`, `services/documents/sensitive_answer_policy.py` | Answer-bank phase depends on #110: downstream consumer wiring and inference for all seven required AI task categories remain unproven, notably FREE_FORM_ANSWERS has no production consumer usage; exact-readback-source execution not performed.; blocked_by: #110 |

### Phase N - APPLICATION AUTOMATION FRAMEWORK (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| ApplicationAdapter | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/application_adapter.py`, `services/applications/provider_registry.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| ATS routing | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/application_links.py`, `services/ats_detection/detector.py`, `services/applications/provider_registry.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| persistent browser profiles | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/browser_profiles.py`, `services/applications/browser_profile_acl.py`, `services/applications/browser_profile_metadata.py` | Persistent sign-in against a real site and original/pre-existing Windows browser-profile readmission remain unproven; remaining Chromium internals gap recorded by #172.; blocked_by: #172 |
| generic form classifier | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/form_analysis.py`, `services/applications/form_classification_receipts.py`, `services/applications/form_review.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| application state | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/state_machine.py`, `packages/persistence/models.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| attempts | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/attempt_history.py`, `services/applications/run_requests.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| step trace | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/state_machine.py`, `workers/tasks.py`, `packages/persistence/models.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase O - REAL ATS ADAPTERS (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| Greenhouse | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/adapters/greenhouse.py`, `tests/unit/test_application_adapter_contract.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| Lever | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/adapters/lever.py`, `services/applications/adapters/lever_markup.py`, `tests/unit/test_application_adapter_contract.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| Ashby | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/adapters/ashby.py`, `tests/unit/test_application_adapter_contract.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase P - REVIEW / INTERVENTION (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| CAPTCHA pause | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/review_queue.py`, `services/applications/form_review.py`, `apps/web/src/application-review-queue.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| login pause | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/manual_auth.py`, `services/applications/manual_auth_isolated.py`, `services/applications/manual_auth_recovery.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| unknown question | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/form_review.py`, `services/applications/review_queue.py`, `services/answers/question_sensitivity.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| sensitive question | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/answers/question_sensitivity.py`, `services/applications/answer_review_gate.py`, `services/documents/sensitive_answer_policy.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| resume workflow | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/answer_resume.py`, `apps/api/application_answer_resume.py`, `apps/web/src/application-review-answers.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase Q - AUTO-APPLY RULE ENGINE (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| rules | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/rule_engine.py`, `services/applications/auto_submit_rule.py`, `services/applications/rule_receipts.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| limits | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/rule_gate.py`, `services/applications/configuration.py`, `services/automation/default_policy.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| confidence gates | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/rule_gate.py`, `services/applications/rule_engine.py`, `services/applications/auto_submit_facts.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| source policies | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/automation/source_submission_policy.py`, `services/applications/campaign_policy.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| global switches | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/automation/global_switches.py`, `apps/web/src/automation-global-switches.tsx`, `apps/web/src/automation-screen.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase R - APPLICATION TRACKER (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| pipeline | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/tracking/applications.py`, `services/applications/state_machine.py`, `apps/web/src/applications-ledger.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| history | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/tracking/applications.py`, `services/tracking/job_tasks.py`, `apps/web/src/application-history.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| notes | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/tracking/applications.py`, `packages/persistence/models.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| audit | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/tracking/applications.py`, `packages/persistence/models.py`, `services/applications/attempt_history.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| confirmation | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/applications/confirmation_detection.py`, `services/applications/user_confirmation.py`, `services/applications/confirmation_recovery.py`, `apps/web/src/application-confirmation-recovery.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase S - DASHBOARD / ANALYTICS / DIAGNOSTICS (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| dashboard | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/analytics.py`, `apps/web/src/dashboard-overview.tsx`, `apps/web/src/dashboard-metrics.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| source health | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/runtime_health.py`, `apps/web/src/company-sources.tsx`, `apps/web/src/company-source-monitoring.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| company discovery activity | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/company_discovery/activity.py`, `apps/api/company_discovery_activity.py`, `apps/web/src/company-discovery-activity.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| automation queue | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/automation/queue_pause.py`, `apps/web/src/automation-screen.tsx`, `apps/web/src/company-discovery-queue.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| worker health | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `services/runtime_health.py`, `workers/main.py`, `apps/api/runtime_routes.py` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| errors | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `workers/operations.py`, `apps/api/agent_diagnostics.py`, `apps/web/src/activity-ledger.tsx` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |
| basic analytics | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/analytics.py`, `apps/web/src/analytics.tsx`, `services/analytics` | Recorded phase evidence and current source/tests exist; no exact-readback-source execution was performed for this criterion in this slice. |

### Phase T - MOCK END-TO-END TESTING (BLOCKED)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| mock aggregator | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `fixtures/mock_server.py`, `services/discovery/pipeline.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| company discovery | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/company_discovery/flywheel.py`, `services/company_discovery/search.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| ATS discovery | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/ats_detection/detector.py`, `services/company_discovery/career_pages.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| employer enumeration | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/company_discovery/sources.py`, `services/company_discovery/ats_enrollment.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| dedupe | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/dedupe/ingestion_identity.py`, `services/dedupe/routes.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| scoring | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/matching/engine.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| document generation | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/documents/generate.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| application | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/applications/mock_adapter.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |
| confirmation | BLOCKED | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `tools/dev/compose_smoke.py`, `cli/mock_e2e.py`, `services/applications/confirmation_detection.py`, `services/applications/mock_adapter.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json`, `tests/integration/test_phase_t_public_api_readback_291.py` | Guarded disposable Compose mock E2E PASS and artifacts are recorded for exact protected merge-group run 51942623519 job 160596524556 on 03f41d965/tree 4ecdc90d (protected receipt); continuous-pipeline form fill, validation, confirmation and tracking in one flow plus sustained/live operation remain unproven (#156); Compose was not rerun on this readback source; a separate local mounted-API normal-caller proof passed on this source for mock discovery, company/ATS discovery, employer enumeration, dedupe, scoring and document preparation (tests/integration/test_phase_t_public_api_readback_291.py), without browser or application submission.; blocked_by: #156 |

### Phase U - CONTROLLED LIVE DISCOVERY TEST (NOT_RUN)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| Test several real public sources read-only. | NOT_RUN | NOT_EXECUTED | - | Live-only multi-source read-only public discovery sweep was not executed; this dispatch prohibits real provider/network operation and external submission; tracked separately outside the local Definition of Done. |

### Phase V - DEPLOYMENT VALIDATION (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| Docker build | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `infra/docker/Dockerfile`, `compose.yml`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | Exact protected merge-group fixture validation on 03f41d965/tree 4ecdc90d records Docker build of all services including frontend build (protected receipt); earlier local PASS on 09e7f89e8 is also recorded; not rerun on exact readback source and installed/production deployment remains unproven. |
| Docker Compose | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `compose.yml`, `tools/dev/compose_smoke.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | Exact protected merge-group fixture validation on 03f41d965/tree 4ecdc90d records Compose stack startup with 10 healthy long-running services and migrations (protected receipt); earlier local PASS on 09e7f89e8 is also recorded; not rerun on exact readback source and production/live limits remain. |
| migrations | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `migrations`, `packages/persistence/models.py`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | Exact protected merge-group fixture validation on 03f41d965/tree 4ecdc90d records migrate container ran and exited during the successful launcher step (protected receipt); no independent migration-count/exit-code artifact beyond that run; not rerun on exact readback source. |
| health checks | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/api/runtime_routes.py`, `compose.yml`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | Exact protected merge-group fixture validation on 03f41d965/tree 4ecdc90d records all 10 long-running services healthy with worker/document/application/confirmation paths exercised (protected receipt); earlier local PASS on 09e7f89e8 is also recorded; not rerun on exact readback source. |
| worker checks | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `workers/main.py`, `workers/tasks.py`, `compose.yml`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | Exact protected merge-group fixture validation on 03f41d965/tree 4ecdc90d records worker, document, application and confirmation paths through Redis/RQ/PostgreSQL fixture and recovery/backup negative controls (protected receipt); not rerun on exact readback source. |
| frontend build | PARTIAL | RECORDED_EVIDENCE | `docs/evidence/2026-12-20-mj-req-290-implementation-phases.json`, `apps/web/package.json`, `apps/web/src`, `docs/evidence/2026-12-26-mj-req-290-protected-merge-group-receipt.json` | Exact protected merge-group fixture validation on 03f41d965/tree 4ecdc90d records frontend npm run build and 15/15 settings browser XML tests passed (protected receipt); earlier local PASS on 09e7f89e8 is also recorded; not rerun on exact readback source. |

### Phase W - FINAL AUDIT (PARTIAL)

| Criterion | Status | Verification | Evidence | Gap / blocked by |
| --- | --- | --- | --- | --- |
| TODO | PASS | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| FIXME | PASS | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| pass | PARTIAL | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | 249 bare pass lines across 125 tracked source files and 190 swallowed-exception pattern matches across 95 files remain; not removed or rewritten. |
| NotImplemented | PARTIAL | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json`, `tools/dev/local_ci.py` | Five raise NotImplementedError sites remain in tools/dev/local_ci.py and four catch clauses reference NotImplementedError in cli/local_backup.py and services/ai/providers/transport.py; not fixed. |
| placeholder | PARTIAL | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | 102 placeholder-token matches across 47 files, predominantly web input placeholder attributes, require manual review; not retired. |
| mock production data | NOT_RUN | NOT_EXECUTED | - | Manual data-provenance review for mock production data was not executed; static scans cannot prove absence. |
| hard-coded secrets | PASS | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
| swallowed exceptions | PARTIAL | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | 190 swallowed-exception pattern matches across 95 tracked source files remain; not rewritten; prior bounded audit recorded 26 except Exception: pass sites. |
| dead code | NOT_RUN | NOT_EXECUTED | - | No reliable bounded automated dead-code detector was applied and manual dead-code review was not executed in this slice. |
| unsafe debug behavior | PASS | LOCAL_EXECUTED | `docs/evidence/2026-12-27-mj-req-290-phase-readback-evidence.json` | - |
