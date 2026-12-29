# MJ-REQ-100 (#101) acceptance reconciliation — 2026-12-22

## Decision

**Issue #101 / MJ-REQ-100 remains OPEN/PARTIAL. Not ready for `Closes #101`.** The grounding hardening from `de93596c4` and this evidence record may be published as `Refs #101`. Two acceptance points still need an owner decision or code change (see Open items).

- Base: `origin/main` `2e5df0d91` (after PR #1897 and PR #1892 merged).
- Carried commits: `6c15f2838` (cherry-pick of `de93596c4`, branch `MulattoTech/claude-101-next`, not previously on main) and this record.
- Environment: Windows, system Python, shared `node_modules` via a temporary junction that was removed afterwards.

## Criteria mapping

Issue text: generate job-specific letters from verified company, position, responsibilities, required skills, career facts, relevant accomplishments and verified company context. Do not hallucinate company details.

| Criterion | Evidence (test) | Status |
| --- | --- | --- |
| Position, company, responsibilities and skills appear from posting evidence | `tests/unit/test_cover_letter.py::test_job_specific_letter_uses_only_approved_facts_and_exact_posting_evidence` | MET (synthetic) |
| Career facts limited to approved, verified, sourced, confident facts | `test_only_approved_sourced_confident_facts_can_rank_and_no_match_fails_closed`; `test_cover_letter_preview.py::test_missing_approved_matching_facts_fail_closed` | MET |
| Relevant accomplishment used; unverified claim omitted | `test_cover_letter.py::test_relevant_verified_accomplishment_is_grounded_and_unverified_claim_is_omitted` | MET |
| Ranking by exact overlap, stable ties | `test_cover_letter.py::test_facts_are_ranked_by_exact_posting_token_overlap_with_stable_ties` | MET |
| No matching facts or missing job evidence fails closed | `test_cover_letter.py::test_missing_job_evidence_or_matching_approved_facts_blocks_preparation`; `tests/integration/test_cover_letter_preview_api.py::test_missing_approved_matching_facts_fail_without_creating_documents` | MET |
| Saved letter reads back facts and rejects unsupported company claims | `tests/unit/test_cover_letter_facts_101.py::test_saved_letter_reads_back_job_facts_and_rejects_unsupported_company_claim` | MET (readback in unit fixture) |
| Ranked fact IDs and match terms survive a reopened SQLite history | `tests/integration/test_cover_letter_workflow.py::test_relevance_ranking_is_preserved_in_durable_generation_history` | MET |
| Verified company context used only when reviewed and source-identity verified | `tests/integration/test_company_context.py::test_user_context_stays_unverified_and_unusable_without_verified_company_domain`; `test_wrong_company_or_source_host_cannot_be_approved`; `tests/integration/test_company_context_documents.py::test_letter_includes_only_reviewed_context_and_preserves_source_snapshot`; `test_letter_omits_absent_unverified_or_unapproved_context` | MET |
| Context snapshot retained after database reopen | `tests/integration/test_company_context_documents.py::test_approved_context_is_snapshotted_in_generated_letter_after_database_reopen` | MET |
| No hallucinated company details in generated company summaries | `tests/unit/test_company_summary_support_101.py` (7 tests: whole-word claims, markup/hidden text, unterminated markup, truncation, page-block joins, attributed statements, punctuation-only claims); `d24d3e9ed` integration updates in `tests/integration/test_company_context_refresh.py` | PARTIAL — see open items |
| "Verified company" as a gate for the letter itself | `services/documents/cover_letter.py` records `company_identity` (default `SOURCE_LISTED`; manual capture `USER_ENTERED_UNVERIFIED`) but does not refuse a letter when identity is unverified | OPEN — see open items |

## Checks run on the carried revision

| Check | Result |
| --- | --- |
| `pytest` focused: `tests/unit/test_cover_letter.py`, `test_cover_letter_facts_101.py`, `test_cover_letter_preview.py`, `test_company_summary_support_101.py`; `tests/integration/test_cover_letter_workflow.py`, `test_cover_letter_preview_api.py`, `test_company_context.py`, `test_company_context_refresh.py`, `test_company_context_refresh_mount.py`, `test_company_context_documents.py`, `test_unique_cover_letter_document_provenance.py`, `test_reviewed_cover_letter_prepare_binding.py` | 113 passed, 1 skipped, 110 subtests passed |
| `vitest run src/company-generated-context.test.tsx src/company-context-history.test.tsx` | 16 passed |

## Not run

Full Python suite, PostgreSQL/Redis gate, Compose, image build, browser/E2E, TypeScript/Vite production build, screenshots, live providers and employer pages, hosted CI and independent review. All fixtures are synthetic. External application submission remains OFF.

## Open items

1. **Resolved locally (owner decision).** New letters are blocked unless the company identity is verified server-side. Unverified companies still get a resume and other non-letter artifacts from preparation; the omitted letter and its reason are recorded in the `DOCUMENTS_PREPARED` audit event (`omitted_documents`): the job's single company-feed source must resolve to a verified company domain and career host (`company_identity_verified`). Preview and approval return `COVER_LETTER_COMPANY_UNVERIFIED` (422) and write nothing; a reviewed letter cannot be attached to a blocked preparation. The review UI shows the reason. Saved letters are not deleted, regenerated or re-gated; history reads and validation still rebuild them without the gate. Tests: `tests/unit/test_cover_letter_company_gate.py`, `test_unverified_company_identity_blocks_preview_before_drafting`, `test_unverified_company_blocks_new_letter_but_saved_letter_stays_readable`, `test_unverified_company_blocks_preview_and_approval_with_stable_reason`, and the vitest case in `cover-letter-review-preview.test.tsx`.
2. **Resolved locally.** A generated `company_name` must now equal the verified company or one of its verified aliases, otherwise `_summary_result` refuses the revision with `COMPANY_CONTEXT_SUMMARY_INVALID` before saving (5 negative and positive tests in `tests/unit/test_company_summary_support_101.py`).
3. **Lexical grounding only.** A whole-word quote can drop a negation or qualifier.
4. **Excerpt size.** Only the first 8,000 characters of raw markup are checked; real pages are not measured.
5. **Live-provider, deployment, PostgreSQL and hosted acceptance** remain NOT_RUN.
