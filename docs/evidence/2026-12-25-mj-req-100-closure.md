# MJ-REQ-100 (#101) 1.0 acceptance closure evidence — 2026-12-25

## Decision and scope

**MJ-REQ-100 is PASS for its 1.0 acceptance criteria under the owner decision recorded 2026-12-25; issue #101 remains OPEN.** The owner accepted word-for-word source quotes for company claims and requires the whole source sentence to be shown during cover-letter review. A meaning/entailment check is explicitly deferred to post-1.0 follow-up #2159 and is not claimed here. No product code changed in this acceptance record.

The decision is recorded in [the 2026-12-25 owner comment on issue #101](https://github.com/MulattoTech/MJobs/issues/101#issuecomment-8060952954).

The verified scope is the requirement text in issue #101: job-specific letters use the verified company, position, responsibilities, required skills, career facts, relevant accomplishments and verified company context, and do not invent company details. Synthetic tests establish these local rules; they do not establish live employer accuracy, deployment, or provider behavior.

## Criteria and evidence

| Criterion | Evidence inspected and executed | Result |
| --- | --- | --- |
| Job-specific letter uses company and posting fields, and relevant career facts/accomplishments are eligible, approved, sourced and ranked | Focused tests in `tests/unit/test_cover_letter.py`, `tests/unit/test_cover_letter_facts_101.py`, `tests/unit/test_cover_letter_preview.py`, `tests/integration/test_cover_letter_workflow.py`, `tests/integration/test_cover_letter_preview_api.py`, and `tests/integration/test_reviewed_cover_letter_prepare_binding.py`; prior detailed receipt in `docs/evidence/2026-12-21-mj-req-100-local-acceptance.md` | PASS, synthetic local fixtures |
| Company context is identity-verified and reviewed, its claims match the verified company, and saved context/provenance survives readback | Focused tests in `tests/unit/test_company_summary_support_101.py`, `tests/unit/test_cover_letter_company_gate.py`, `tests/integration/test_company_context.py`, `tests/integration/test_company_context_refresh.py`, `tests/integration/test_company_context_refresh_mount.py`, `tests/integration/test_company_context_documents.py`, and `tests/integration/test_unique_cover_letter_document_provenance.py`; prior reconciliation in `docs/evidence/2026-12-22-mj-req-100-acceptance-reconciliation.md` | PASS, synthetic local fixtures |
| Every generated company claim has a whole source sentence visible in review, including quotes crossing statement lines; saved-letter history retains source sentences | `tests/unit/test_company_claim_sources.py`, `tests/integration/test_company_claim_line_breaks.py`, and web component/test sources `apps/web/src/company-claim-sources.tsx`, `apps/web/src/company-claim-sources.test.tsx`, and `apps/web/src/cover-letter-review-preview.test.tsx`; exact merge-head CI web and integration jobs below | PASS for the owner-defined 1.0 quote-and-sentence rule |
| Meaning-level entailment, including preserving every qualifier and negation | Owner explicitly deferred this beyond 1.0; #2159 tracks the follow-up | NOT_MET, deferred by owner decision; does not block 1.0 PASS |

## Local validation on latest merged main `19b27b0ebcbe0f9c0f86d6c459d70a450341ae09`

- `python -m pytest -q tests/unit/test_cover_letter.py tests/unit/test_cover_letter_facts_101.py tests/unit/test_cover_letter_preview.py tests/unit/test_company_summary_support_101.py tests/unit/test_cover_letter_company_gate.py tests/unit/test_company_claim_sources.py tests/integration/test_cover_letter_workflow.py tests/integration/test_cover_letter_preview_api.py tests/integration/test_company_context.py tests/integration/test_company_context_refresh.py tests/integration/test_company_context_refresh_mount.py tests/integration/test_company_context_documents.py tests/integration/test_unique_cover_letter_document_provenance.py tests/integration/test_reviewed_cover_letter_prepare_binding.py tests/integration/test_company_claim_line_breaks.py` — **157 passed, 1 skipped, 1,002 subtests passed** (107.51s).
- `npm --prefix apps/web run build` — **FAIL / NOT_RUN**: this checkout has no installed `tsc` executable (`'tsc' is not recognized`). The immediately following focused browser file reported **3 skipped** because `apps/web/dist/index.html` was unavailable; no browser runtime claim is made from that local attempt.
- The exact-main hosted Web / Vitest and production build and all integration jobs listed below succeeded, including the current-main merge-group required check. These are reported as hosted results, not as local executions.
- Full repository suites and any unlisted provider, deployment, or live-employer checks are **NOT_RUN**. No external application submission occurred.

## GitHub check receipts (GitHub API job lists read 2026-12-25)

PR #2173 merged at `2026-12-25T11:21:36Z`, head `476ba6ebc50a25fbcefc057544ecb65e8107e741`, into the merge-group result below. Its final successful `CI - fast` run was **51773140266**, event `pull_request`, created `2026-12-25T10:49:49Z`, updated `2026-12-25T10:55:41Z`, head SHA `476ba6ebc50a25fbcefc057544ecb65e8107e741`:

| Check/job name from API | Result | Job ID | Started | Completed |
| --- | --- | ---: | --- | --- |
| Scope / heavy jobs needed | success | 160055106041 | 2026-12-25T10:50:23Z | 2026-12-25T10:50:31Z |
| Dependency review worker / Dependencies / introduced vulnerabilities | success | 160055106229 | 2026-12-25T10:50:33Z | 2026-12-25T10:50:42Z |
| Secret scan worker / Security / secret scan | success | 160055106630 | 2026-12-25T10:50:04Z | 2026-12-25T10:50:20Z |
| Web / Vitest and production build | success | 160055373877 | 2026-12-25T10:52:01Z | 2026-12-25T10:53:58Z |
| Python / unit and integrity | success | 160055373878 | 2026-12-25T10:50:57Z | 2026-12-25T10:54:42Z |
| Repository / policy and docs | success | 160055373907 | 2026-12-25T10:51:44Z | 2026-12-25T10:51:57Z |
| Connected acceptance worker | skipped | 160055376107 | 2026-12-25T10:50:31Z | 2026-12-25T10:50:31Z |
| Integration worker | skipped | 160055376419 | 2026-12-25T10:50:31Z | 2026-12-25T10:50:31Z |
| CI / required | success | 160057000148 | 2026-12-25T10:55:35Z | 2026-12-25T10:55:40Z |

After merge, current-main merge-group `CI - fast` run **51774065466**, event `merge_group`, head SHA `f7b269419355a6a2419ce471d1cf60af7eb608fa`, created `2026-12-25T10:57:33Z`, updated `2026-12-25T11:21:28Z`, had these applicable jobs:

| Check/job name from API | Result | Job ID | Started | Completed |
| --- | --- | ---: | --- | --- |
| Web / Vitest and production build | success | 160059726330 | 2026-12-25T11:02:44Z | 2026-12-25T11:04:39Z |
| Python / unit and integrity | success | 160059726358 | 2026-12-25T11:01:55Z | 2026-12-25T11:05:37Z |
| Repository / policy and docs | success | 160059726336 | 2026-12-25T11:02:40Z | 2026-12-25T11:02:55Z |
| Connected acceptance worker / Disposable Compose / mock end-to-end (run) | success | 160060028536 | 2026-12-25T11:03:42Z | 2026-12-25T11:14:47Z |
| Integration worker / Integration / shard 0 | success | 160060435526 | 2026-12-25T11:03:42Z | 2026-12-25T11:14:37Z |
| Integration worker / Integration / shard 1 | success | 160060435403 | 2026-12-25T11:03:42Z | 2026-12-25T11:15:12Z |
| Integration worker / Integration / shard 2 | success | 160060435421 | 2026-12-25T11:05:39Z | 2026-12-25T11:18:52Z |
| Integration worker / Integration / shard 3 | success | 160060435404 | 2026-12-25T11:07:18Z | 2026-12-25T11:21:04Z |
| Integration worker / Integration / shard 4 | success | 160060435390 | 2026-12-25T11:05:40Z | 2026-12-25T11:16:21Z |
| Integration worker / Integration / shard 5 | success | 160060435424 | 2026-12-25T11:06:15Z | 2026-12-25T11:16:58Z |
| Integration worker / Integration / shard 6 | success | 160060435395 | 2026-12-25T11:05:41Z | 2026-12-25T11:18:40Z |
| Integration worker / Integration / shard 7 | success | 160060435477 | 2026-12-25T11:07:25Z | 2026-12-25T11:20:34Z |
| Integration worker / Integration / PostgreSQL and Redis | success | 160067389996 | 2026-12-25T11:21:07Z | 2026-12-25T11:21:18Z |
| CI / required | success | 160067478589 | 2026-12-25T11:21:20Z | 2026-12-25T11:21:27Z |

The PR-head integration and connected-acceptance jobs were skipped; the later current-main merge-group run above contains successful integration shards and connected acceptance. Skips are not counted as passes.

## Files and disposition

This record supports the `PASS` result in `planning/CAPABILITY_MATRIX.json` and its derived entry in `planning/REQUIREMENT_INDEX.json`. Issue #101 remains open; this PR is evidence/planning only and does not close it. Semantic entailment, live provider behavior, live employer pages and deployment remain outside the proven 1.0 criteria or NOT_RUN as stated above.
