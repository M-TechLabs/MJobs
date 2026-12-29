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
| Every generated company claim has a whole source sentence visible in review, including quotes crossing statement lines; saved-letter history retains source sentences | `tests/unit/test_company_claim_sources.py`, `tests/integration/test_company_claim_line_breaks.py`, and web component/test sources `apps/web/src/company-claim-sources.tsx`, `apps/web/src/company-claim-sources.test.tsx`, and `apps/web/src/cover-letter-review-preview.test.tsx`; hosted Web/Vitest and integration results are identified by exact run and SHA below. The browser file `tests/browser/test_cover_letter_claim_sources.py` is not run by hosted CI. | PASS for the owner-defined 1.0 quote-and-sentence rule |
| Meaning-level entailment, including preserving every qualifier and negation | Owner explicitly deferred this beyond 1.0; #2159 tracks the follow-up | NOT_MET, deferred by owner decision; does not block 1.0 PASS |

## Local validation on merged main SHA `19b27b0ebcbe0f9c0f86d6c459d70a450341ae09`

- `python -m pytest -q tests/unit/test_cover_letter.py tests/unit/test_cover_letter_facts_101.py tests/unit/test_cover_letter_preview.py tests/unit/test_company_summary_support_101.py tests/unit/test_cover_letter_company_gate.py tests/unit/test_company_claim_sources.py tests/integration/test_cover_letter_workflow.py tests/integration/test_cover_letter_preview_api.py tests/integration/test_company_context.py tests/integration/test_company_context_refresh.py tests/integration/test_company_context_refresh_mount.py tests/integration/test_company_context_documents.py tests/integration/test_unique_cover_letter_document_provenance.py tests/integration/test_reviewed_cover_letter_prepare_binding.py tests/integration/test_company_claim_line_breaks.py` — **157 passed, 1 skipped, 1,002 subtests passed** (107.51s).
- `npm --prefix apps/web run build` — **FAIL / NOT_RUN**: this checkout has no installed `tsc` executable (`'tsc' is not recognized`). The immediately following focused browser file reported **3 skipped** because `apps/web/dist/index.html` was unavailable; no browser runtime claim is made from that local attempt.
- The hosted runs below are separated by event and exact SHA. Merge-group CI on `19b27b0` ran its integration shards; later push CI on that SHA skipped the integration and connected-acceptance jobs. The push CI on `f7b2694` immediately after #2173 merged also skipped those heavy jobs. The browser test file above is not invoked by any hosted workflow in this repository.
- Preceding-text coverage is provided by `tests/unit/test_company_claim_sources.py::test_list_lead_in_and_previous_text_accompany_a_list_item`, `::test_quote_across_statement_lines_shows_the_whole_sentence`, and `::test_quote_across_list_lines_keeps_the_lead_in`; these unit tests ran in the focused local pytest command above. The web component test `apps/web/src/cover-letter-review-preview.test.tsx` case `accepts and labels reviewed source-grounded generated company context` asserts that `Text just before: Our history.` renders. GitHub reports the Web / Vitest job result, not individual test names. The browser file `tests/browser/test_cover_letter_claim_sources.py` is not referenced by hosted workflow commands and was not run by hosted CI; the local attempt skipped it because `apps/web/dist/index.html` was absent.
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

Merge-group `CI - fast` run **51774065466** had head SHA `f7b269419355a6a2419ce471d1cf60af7eb608fa`, created `2026-12-25T10:57:33Z`, and updated/completed `2026-12-25T11:21:28Z`, conclusion `success`. PR #2173 merged at `2026-12-25T11:21:36Z`, so run 51774065466 finished eight seconds before that merge and is pre-merge evidence, not an after-merge current-main run.

The actual post-merge push `CI - fast` run on `f7b2694` was **51777079357**, event `push`, created `2026-12-25T11:21:37Z`, updated/completed `2026-12-25T11:25:43Z`, head SHA `f7b269419355a6a2419ce471d1cf60af7eb608fa`, overall conclusion `success`:

| Check/job name from API | Result | Job ID | Started | Completed |
| --- | --- | ---: | --- | --- |
| Scope / heavy jobs needed | success | 160067609033 | 2026-12-25T11:21:40Z | 2026-12-25T11:21:49Z |
| Secret scan worker | skipped | 160067610700 | 2026-12-25T11:21:38Z | 2026-12-25T11:21:38Z |
| Dependency review worker | skipped | 160067611296 | 2026-12-25T11:21:38Z | 2026-12-25T11:21:38Z |
| Repository / policy and docs | success | 160067679250 | 2026-12-25T11:21:51Z | 2026-12-25T11:22:04Z |
| Web / Vitest and production build | success | 160067679261 | 2026-12-25T11:21:51Z | 2026-12-25T11:23:31Z |
| Python / unit and integrity | success | 160067679289 | 2026-12-25T11:21:51Z | 2026-12-25T11:25:31Z |
| Connected acceptance worker | skipped | 160067680745 | 2026-12-25T11:21:49Z | 2026-12-25T11:21:49Z |
| Integration worker | skipped | 160067681069 | 2026-12-25T11:21:49Z | 2026-12-25T11:21:49Z |
| CI / required | success | 160069139802 | 2026-12-25T11:25:34Z | 2026-12-25T11:25:43Z |

Merge-group `CI - fast` run **51776394654** tested head SHA `19b27b0ebcbe0f9c0f86d6c459d70a450341ae09`, event `merge_group`, created `2026-12-25T11:16:03Z`, updated/completed `2026-12-25T11:37:46Z`, overall conclusion `success`. This is the merge-group result for the 19b27b0 candidate; it is not described as a post-merge push run.

| Check/job name from API | Result | Job ID | Started | Completed |
| --- | --- | ---: | --- | --- |
| Web / Vitest and production build | success | 160065535143 | 2026-12-25T11:16:22Z | 2026-12-25T11:18:18Z |
| Python / unit and integrity | success | 160065535180 | 2026-12-25T11:16:23Z | 2026-12-25T11:19:53Z |
| Repository / policy and docs | success | 160065534997 | 2026-12-25T11:16:22Z | 2026-12-25T11:16:38Z |
| Connected acceptance worker / Disposable Compose / mock end-to-end (run) | success | 160065598989 | 2026-12-25T11:16:32Z | 2026-12-25T11:26:30Z |
| Integration worker / Integration / shard 0 | success | 160065645331 | 2026-12-25T11:16:42Z | 2026-12-25T11:27:00Z |
| Integration worker / Integration / shard 1 | success | 160065645290 | 2026-12-25T11:16:39Z | 2026-12-25T11:27:24Z |
| Integration worker / Integration / shard 2 | success | 160065645348 | 2026-12-25T11:16:41Z | 2026-12-25T11:30:02Z |
| Integration worker / Integration / shard 3 | success | 160065645401 | 2026-12-25T11:17:26Z | 2026-12-25T11:27:45Z |
| Integration worker / Integration / shard 4 | success | 160065645262 | 2026-12-25T11:16:58Z | 2026-12-25T11:30:17Z |
| Integration worker / Integration / shard 5 | success | 160065645277 | 2026-12-25T11:16:39Z | 2026-12-25T11:30:11Z |
| Integration worker / Integration / shard 6 | success | 160065645387 | 2026-12-25T11:17:01Z | 2026-12-25T11:28:18Z |
| Integration worker / Integration / shard 7 | success | 160065645369 | 2026-12-25T11:17:30Z | 2026-12-25T11:37:26Z |
| Integration worker / Integration / PostgreSQL and Redis | success | 160073730944 | 2026-12-25T11:37:29Z | 2026-12-25T11:37:36Z |
| CI / required | success | 160073795107 | 2026-12-25T11:37:39Z | 2026-12-25T11:37:46Z |

Later push `CI - fast` run **51779047845** tested exact SHA `19b27b0ebcbe0f9c0f86d6c459d70a450341ae09`, event `push`, created `2026-12-25T11:37:55Z`, updated/completed `2026-12-25T11:42:58Z`, overall conclusion `success`. It ran Python, Web/Vitest, repository/policy, and CI / required successfully; integration and connected acceptance were skipped on this push run:

| Check/job name from API | Result | Job ID | Started | Completed |
| --- | --- | ---: | --- | --- |
| Scope / heavy jobs needed | success | 160073915552 | 2026-12-25T11:37:58Z | 2026-12-25T11:38:05Z |
| Secret scan worker | skipped | 160073917271 | 2026-12-25T11:37:56Z | 2026-12-25T11:37:55Z |
| Dependency review worker | skipped | 160073917498 | 2026-12-25T11:37:56Z | 2026-12-25T11:37:55Z |
| Python / unit and integrity | success | 160073974186 | 2026-12-25T11:38:08Z | 2026-12-25T11:42:42Z |
| Web / Vitest and production build | success | 160073974257 | 2026-12-25T11:38:08Z | 2026-12-25T11:39:58Z |
| Repository / policy and docs | success | 160073974511 | 2026-12-25T11:38:07Z | 2026-12-25T11:38:17Z |
| Connected acceptance worker | skipped | 160073976015 | 2026-12-25T11:38:05Z | 2026-12-25T11:38:05Z |
| Integration worker | skipped | 160073976159 | 2026-12-25T11:38:05Z | 2026-12-25T11:38:05Z |
| CI / required | success | 160075743898 | 2026-12-25T11:42:45Z | 2026-12-25T11:42:57Z |

## Files and disposition

This record supports the `PASS` result in `planning/CAPABILITY_MATRIX.json` and its derived entry in `planning/REQUIREMENT_INDEX.json`. Issue #101 remains open; this PR is evidence/planning only and does not close it. Semantic entailment, live provider behavior, live employer pages and deployment remain outside the proven 1.0 criteria or NOT_RUN as stated above.
