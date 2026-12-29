# CAPABILITY_MATRIX.json reconciliation for closed issues (2026-12-25)

Audited revision (`origin/main`): `db234fbbe19f14575f0f0a992c598088c47ee01e`.
Scope: all **55** entries in `planning/CAPABILITY_MATRIX.json` whose mapped GitHub issue is closed and whose recorded matrix result was not `PASS` (blocks trackers #294 and #295).

This reconciliation changes only `planning/` and `docs/` evidence records. No GitHub issues were reopened, closed, or commented on. No live provider calls, external submissions, secrets, settings, Docker Desktop, or full test suites were used.

## Review update (post-`075795991cf0`)

Independent review of `075795991cf0` returned three corrections applied here:
1. `MJ-REQ-124` (#125) reverted to `PARTIAL`: its issue closing comment explicitly states the canonical matrix remains `PARTIAL` for broader composed acceptance.
2. `MJ-REQ-122.L06` (#361) rationale corrected and kept `NOT_RUN` (non-`PASS`): `jobs.dayforcehcm.com/robots.txt` holds comment lines only (no rules) and neither published terms document covers an anonymous candidate portal visitor (`all_met: false`, `bounded_live_read_only_validation: NOT_PERFORMED`). Although the #361 closing comment references Orca item 95 (2026-12-24), no in-repo owner decision text confirms whether unclear/absent-terms refusals are covered, so it stays non-`PASS` pending explicit owner confirmation.
3. For `MJ-REQ-122.A04`, `A09`, `L02`, `L03`, `L04`, `L05`, explicitly documented that `PASS` rests on the owner's recorded refusal decision (2026-12-24/25) even though each live-read evidence JSON records `all_met: false` and `bounded_live_read_only_validation: NOT_PERFORMED`.

## Summary counts (`planning/CAPABILITY_MATRIX.json`)

- **Promoted to `PASS`:** **36** (22 core/child requirements + 14 `MJ-REQ-122.*` application adapters)
- **Kept non-`PASS` (closed `COMPLETED` — reopen or owner-disposition candidates):** **9** (`MJ-REQ-004`, `MJ-REQ-008`, `MJ-REQ-109`, `MJ-REQ-122.L01`, `MJ-REQ-122.L06`, `MJ-REQ-124`, `MJ-REQ-155`, `MJ-REQ-171`, `MJ-REQ-172`)
- **Kept non-`PASS` (closed `NOT_PLANNED` — do not reopen; evaluation evidence linked):** **10** (`MJ-REQ-017.S03`, `S04`, `S05`, `S06`, `S09`, `F01`, `F02`, `F03`, `F04`, `F05`)
- **Totals:** `PASS: 325, PARTIAL: 27, NOT_RUN: 14` (from baseline `PASS: 289, PARTIAL: 48, NOT_RUN: 29`)
- **Overall `CAPABILITY_MATRIX.json` result:** remains `PARTIAL`

## Targeted headless pytest checks executed on `db234fbbe`

Run sequentially (one at a time) using `H:\DEV\MJobs\.venv\Scripts\python.exe` (Python 3.12.10, pytest 9.2.0):

| Req ID | Issue | Command | Exit | Duration | Result |
| --- | --- | --- | ---: | ---: | --- |
| `MJ-REQ-017` | #18 | `python -m pytest -q -p no:cacheprovider tests/unit/test_remoteok_inventory_identity.py tests/unit/test_remoteok_salary.py tests/integration/test_remoteok.py` | 0 | 11.77s | 62 passed, 1 skipped, 451 subtests passed |
| `MJ-REQ-076` | #77 | `python -m pytest -q -p no:cacheprovider tests/integration/test_board_source_revalidation_076.py` | 0 | 5.83s | 12 passed |
| `MJ-REQ-079` | #80 | `python -m pytest -q -p no:cacheprovider tests/integration/test_discovery_provenance_reviewed_origins_079.py tests/integration/test_verified_domain_feed_lineage_079.py tests/unit/test_source_input_canonical_tenant_079.py` | 0 | 25.33s | 16 passed, 5 skipped |
| `MJ-REQ-084` | #85 | `python -m pytest -q -p no:cacheprovider tests/integration/test_ats_knowledge_handoff_085.py tests/integration/test_application_knowledge.py` | 0 | 12.46s | 22 passed, 5 subtests passed |
| `MJ-REQ-104` | #105 | `python -m pytest -q -p no:cacheprovider tests/unit/test_answer_matching.py tests/unit/test_answer_matching_acceptance.py tests/unit/test_answer_matching_sustain_220.py tests/integration/test_application_answer_matching_api.py` | 0 | 59.06s | 77 passed, 154 subtests passed |
| `MJ-REQ-112` | #113 | `python -m pytest -q -p no:cacheprovider tests/unit/test_job_matching_engine.py tests/integration/test_job_matching_engine_integration.py tests/integration/test_job_match_score_readback_113.py` | 0 | 4.40s | 8 passed |
| `MJ-REQ-113` | #114 | `python -m pytest -q -p no:cacheprovider tests/unit/test_match_components.py tests/integration/test_match_components_integration.py` | 0 | 2.06s | 43 passed |
| `MJ-REQ-124` | #125 | `python -m pytest -q -p no:cacheprovider tests/unit/test_default_automation_policy_124.py tests/unit/test_default_automation_policy_restore_124.py tests/integration/test_default_automation_policy_124.py tests/integration/test_default_automation_policy_enablement_124.py` | 0 | 7.01s | 11 passed (matrix kept `PARTIAL`) |
| `MJ-REQ-126` | #127 | `python -m pytest -q -p no:cacheprovider tests/unit/test_browser_profile_acl.py tests/unit/test_browser_profile_configuration.py tests/integration/test_named_browser_profile.py tests/integration/test_browser_profile_acl_windows.py` | 0 | 12.54s | 67 passed, 1 skipped |
| `MJ-REQ-132` | #133 | `python -m pytest -q -p no:cacheprovider tests/unit/test_multipage_application_state.py tests/integration/test_application_multipage_state_api.py` | 0 | 15.80s | 37 passed, 16 subtests passed |
| `MJ-REQ-152` | #153 | `python -m pytest -q -p no:cacheprovider tests/unit/test_automation_global_switches_152.py tests/integration/test_automation_global_switches_152.py tests/integration/test_automation_execution_switches_152.py tests/integration/test_automation_company_switch_monitoring_152.py` | 0 | 22.90s | 34 passed, 23 subtests passed |
| `MJ-REQ-234` | #235 | `python -m pytest -q -p no:cacheprovider tests/unit/test_source_http_client.py tests/unit/test_arbeitnow_shared_http_234.py tests/unit/test_greenhouse_lever_shared_http_234.py tests/unit/test_browser_shared_http_234.py` | 0 | 2.31s | 44 passed, 7 subtests passed |

Skip boundaries observed in the targeted runs:
- `MJ-REQ-017` (1 skipped): opt-in live provider check (`MJOBS_ENABLE_LIVE_TESTS` not set).
- `MJ-REQ-079` (5 skipped): PostgreSQL-only lineage tests (SQLite cases passed).
- `MJ-REQ-126` (1 skipped): platform-specific test skip on Windows.

## Promoted to `PASS` (36 entries)

### Core and non-122 child requirements (22)

| Req ID | Issue | Merged PR / Owner Decision | Linked Evidence |
| --- | --- | --- | --- |
| `MJ-REQ-017` | #18 | PR #1832; Dylan 2026-12-25 1.0 decision (Remote OK only; remaining initial targets out of 1.0 scope) | `docs/evidence/2026-12-20-mj-req-017-remoteok-inventory.md`, this file, existing 14 linked files |
| `MJ-REQ-055` | #56 | PR #1867 (`a1a0032aa`) | `docs/evidence/finish-company-discovery/verification.md`, existing 2 linked files |
| `MJ-REQ-060` | #61 | PR #1867 (`a1a0032aa`), PR #1759 | `docs/evidence/finish-company-discovery/verification.md`, existing 7 linked files |
| `MJ-REQ-063.D16` | #333 | PR #1984 (ADP activity timeline) | `docs/evidence/2026-12-23-adp-recruiting-detection-acceptance.json`, existing 2 linked files |
| `MJ-REQ-064` | #65 | PR #2016 (all 10 literal detection signals) | `docs/evidence/2026-12-24-mj-req-064-refresh-discovery-endpoint-observation.json`, `docs/evidence/2026-12-21-mj-req-064-redirected-feed-policy.json`, existing 4 linked files |
| `MJ-REQ-074` | #75 | PR #1926 (7 signals, 5 priority classes) | `docs/evidence/2026-12-22-mj-req-074-profile-priority-restart.json`, existing 1 linked file |
| `MJ-REQ-076` | #77 | PR #2027 (board source revalidation) | this file (12 passed), existing 2 linked files |
| `MJ-REQ-079` | #80 | PRs #1308, #1805, #1992 | this file (16 passed, 5 PG-only skipped), existing 5 linked files |
| `MJ-REQ-084` | #85 | PRs #1990, #2025 | this file (22 passed, 5 subtests), existing 3 linked files |
| `MJ-REQ-104` | #105 | Dylan 2026-12-25 1.0 decision (exact, fuzzy, curated semantic sufficient) | this file (77 passed, 154 subtests), existing 7 linked files |
| `MJ-REQ-112` | #113 | PRs #509, #1446, #1546, #2058, #2189 | this file (8 passed), existing 7 linked files |
| `MJ-REQ-113` | #114 | PR #1826 (`fce48abde`, 12-dimension truthfulness) | `docs/evidence/2026-10-10-match-components.json`, this file (43 passed), existing 1 linked file |
| `MJ-REQ-120` | #121 | PR #2024 (all 8 feedback types) | `docs/evidence/2026-12-24-mj-req-120-feedback-scoring.md`, existing 3 linked files |
| `MJ-REQ-126` | #127 | Dylan 2026-12-25 1.0 decision (fake-site manual sign-in sufficient) | this file (67 passed, 1 skipped) |
| `MJ-REQ-132` | #133 | PR #2050; Dylan 2026-12-24 1.0 decision (stop on final submit page) | this file (37 passed, 16 subtests), existing 1 linked file |
| `MJ-REQ-133` | #134 | PR #1952 (review-only/mock dynamic forms) | `docs/evidence/2026-12-23-mj-req-133-dynamic-form-review-gaps.json`, existing 4 linked files |
| `MJ-REQ-137` | #138 | All 4 criteria proven incl. guarded PG, mutation testing, headless Chromium | `docs/evidence/2026-12-24-mj-req-137-postgres-replay-browser.json`, `docs/evidence/2026-12-23-mj-req-137-local-state-machine-slice.json`, existing 4 linked files |
| `MJ-REQ-152` | #153 | PRs #2017, #1929, #2040 (all 6 switches) | this file (34 passed, 23 subtests) |
| `MJ-REQ-192` | #193 | PR #2020 (all 13 job actions + unmocked doc worker PDF) | `docs/evidence/2026-12-21-mj-req-192-job-action-tracking-ui.json`, `docs/evidence/2026-12-22-mj-req-192-job-actions-ui-slice.json`, `docs/evidence/2026-12-24-mj-req-192-document-worker-pdf.json`, existing 4 linked files |
| `MJ-REQ-224` | #225 | PR #2146; Dylan 2026-12-25 scope amendment (7 full stages, 9 review hand-off) | `docs/evidence/2026-12-25-mj-req-224-scope-amendment.md`, existing 16 linked files |
| `MJ-REQ-234` | #235 | Dylan 2026-12-25 1.0 decision (no caching; retry hints + durable backoff) | this file (44 passed, 7 subtests), existing 6 linked files |
| `MJ-REQ-298` | #299 | PR #1858 (`2d0d7a7dd`, local acceptance incl. guarded PG) | `docs/evidence/2026-12-20-mj-req-298-local-acceptance.json` |

### Application adapter child requirements `MJ-REQ-122.*` (14)

All 14 meet their 5 child acceptance criteria (declared exact capabilities, deterministic fixtures and contract tests, bounded live read-only check OR documented site-rules refusal accepted under the owner's recorded refusal decision, recorded limitations and last-tested evidence, and zero anti-bot/access-control circumvention). Public autofill, upload, and external submission remain OFF/unsupported.

**Important note for `A04`, `A09`, `L02`, `L03`, `L04`, `L05`:** Each of these six `PASS` entries rests on the owner's recorded refusal decision (2026-12-24/25) treating the documented `NOT_PERFORMED_SITE_RULES` refusal as satisfying the bounded live check, **although** each live-read evidence JSON itself records `all_met: false` and `bounded_live_read_only_validation: NOT_PERFORMED`.

| Req ID | Issue | Merged PRs | Live Read-Only Basis | Linked Evidence |
| --- | --- | --- | --- | --- |
| `MJ-REQ-122.A01` | #346 | #1962 | Challenge-protected page, fail-closed review | `docs/evidence/2026-10-10-greenhouse-application-adapter.json`, `docs/evidence/2026-12-23-mj-req-122-a01-greenhouse-adapter.json` (+ existing) |
| `MJ-REQ-122.A02` | #347 | #2001, #2034 | HTTP 200 exceeded markup cap, fail-closed | existing 3 linked files |
| `MJ-REQ-122.A03` | #348 | #2012 | HTTP 200 client-rendered shell, fail-closed `NO_FORM` | `docs/evidence/2026-12-23-mj-req-122-a03-ashby-application-adapter.json` |
| `MJ-REQ-122.A04` | #349 | #2009 | `PASS` rests on owner's 2026-12-24 refusal decision; live-read JSON records `all_met: false`, `NOT_PERFORMED` (candidate terms bar automatic access to other users' content/data; reach over job postings unclear) | `docs/evidence/2026-12-23-mj-req-122-a04-smartrecruiters-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-a04-smartrecruiters-live-read.json` |
| `MJ-REQ-122.A05` | #350 | #2033 | HTTP 200 JS shell, fail-closed `NO_FORM` | `docs/evidence/2026-12-23-mj-req-122-a05-workable-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-a05-workable-hardening.json`, `docs/evidence/2026-12-24-mj-req-122-a05-workable-live-read.json` |
| `MJ-REQ-122.A06` | #351 | #1996, #2059, #2102 | HTTP 200 real posting, fail-closed `MARKUP_LIMIT_EXCEEDED`/`CHALLENGE_PRESENT` | `docs/evidence/2026-12-23-mj-req-122-a06-recruitee-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-a06-recruitee-live-read.json`, `docs/evidence/2026-12-24-mj-req-122-a06-recruitee-live-read-followup.json` |
| `MJ-REQ-122.A07` | #352 | #2005 | HTTP 200 non-application `/auto_join` form, review required | `docs/evidence/2026-12-23-mj-req-122-a07-teamtailor-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-a07-teamtailor-live-read.json` |
| `MJ-REQ-122.A08` | #353 | #1973 | HTTP 200 client-rendered shell, fail-closed | `docs/evidence/2026-12-23-mj-req-122-a08-breezy-adapter.json` |
| `MJ-REQ-122.A09` | #354 | #2010 | `PASS` rests on owner's 2026-12-24 refusal decision; live-read JSON records `all_met: false`, `NOT_PERFORMED` (terms bar robots/automated devices from monitoring or copying Service content) | `docs/evidence/2026-12-23-mj-req-122-a09-bamboohr-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-a09-bamboohr-live-read.json` |
| `MJ-REQ-122.A10` | #355 | #1988, #2036, #2078 | HTTP 200 real employer static form, 6 review entries | `docs/evidence/2026-12-23-mj-req-122-a10-generic-html-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-a10-generic-html-raw-text.json`, `docs/evidence/2026-12-24-mj-req-122-a10-generic-html-live-readonly.json` |
| `MJ-REQ-122.L02` | #357 | #2042 | `PASS` rests on owner's 2026-12-24 refusal decision; live-read JSON records `all_met: false`, `NOT_PERFORMED` (website terms bar any automatic device; reach over hosted career portals unclear) | `docs/evidence/2026-12-24-mj-req-122-l02-icims-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-l02-icims-live-read.json` |
| `MJ-REQ-122.L03` | #358 | #1995 | `PASS` rests on owner's 2026-12-25 refusal decision on #358; live-read JSON records `all_met: false`, `NOT_PERFORMED` (terms bar scraping site materials; reach over one automated read unclear) | `docs/evidence/2026-12-23-mj-req-122-l03-jobvite-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-l03-jobvite-live-read.json` |
| `MJ-REQ-122.L04` | #359 | #1998 | `PASS` rests on owner's 2026-12-24 refusal decision; live-read JSON records `all_met: false`, `NOT_PERFORMED` (`sap.com/robots.txt` disallows all paths for generic clients; no visitor terms found) | `docs/evidence/2026-12-23-mj-req-122-l04-successfactors-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-l04-successfactors-live-read.json` |
| `MJ-REQ-122.L05` | #360 | #2013, #2052 | `PASS` rests on owner's 2026-12-24 refusal decision; live-read JSON records `all_met: false`, `NOT_PERFORMED` (Oracle website terms bar robots/automated access without written permission; no separate permitting terms found) | `docs/evidence/2026-12-23-mj-req-122-l05-taleo-adapter.json`, `docs/evidence/2026-12-24-mj-req-122-l05-taleo-live-read.json`, `docs/evidence/2026-12-24-mj-req-122-l05-taleo-review-fix.json` |

## Closed `COMPLETED` issues kept non-`PASS` — reopen or owner-disposition candidates (9)

No issues were reopened or commented on by this task.

| Req ID | Issue | Matrix Status Kept | Closed Date | In #294 Scope | Missing Criterion / Reason Kept Non-`PASS` |
| --- | --- | --- | --- | --- | --- |
| `MJ-REQ-004` | #5 | `PARTIAL` | 2026-12-20 | Yes | Linked `verification.md` and `docs/evidence/2026-12-05-mj-req-004-merged-rq-timeouts-518060e2.md`. Remaining unverified bounds: DB connect/DNS/pre-ping/network/reset/recovery/finalization bounds, synchronous diagnostic filesystem hard-preemption, and native Linux detached-descendant containment (accepted post-1.0 POSIX limit in `verification.md`, but no explicit owner waiver comment on #5 for the other remaining bounds). |
| `MJ-REQ-008` | #9 | `PARTIAL` | 2026-12-20 | Yes | Linked `docs/evidence/2026-12-20-mj-req-008-journal-integrity.json`. Missing literal criterion: **physical host restart** (and power-loss durability). Excluded in the evidence doc under Finish Line 1.0, but no explicit owner waiver comment appears on #9; the last comment on #9 states PR #1825 ended without implementing code. |
| `MJ-REQ-109` | #110 | `PARTIAL` | 2026-12-14 | No | Linked `docs/evidence/2026-11-09-web-82ee-task-settings-acceptance.json`. Missing: connected-browser acceptance test (`tests/browser/test_ai_seven_task_settings_acceptance.py` recorded `NOT_RUN`) and downstream consumer/inference evidence. |
| `MJ-REQ-122.L01` | #356 | `NOT_RUN` | 2026-12-16 | No | No five-criterion adapter acceptance audit and no `docs/evidence/` file covering a bounded live read-only check or site-rules refusal. Its last comment states PR #680 is deferred/unmerged and that #356 remains open. |
| `MJ-REQ-122.L06` | #361 | `NOT_RUN` | 2026-12-24 | Yes | `docs/evidence/2026-12-24-mj-req-122-l06-dayforce-live-read.json` records `jobs.dayforcehcm.com/robots.txt` holds comment lines only (no User-agent/Allow/Disallow rule) and neither published terms document covers an anonymous candidate portal visitor (`all_met: false`, `bounded_live_read_only_validation: NOT_PERFORMED`). Closing comment cites Orca item 95 (2026-12-24), which is not reproduced in-repo to confirm coverage of unclear/absent-terms refusals, so kept non-`PASS` pending explicit owner confirmation. |
| `MJ-REQ-124` | #125 | `PARTIAL` | 2026-12-24 | Yes | First-run defaults and explicit unattended-submission opt-in passed 11 targeted tests on `db234fbbe`, but the #125 closing comment explicitly states the canonical matrix remains `PARTIAL` for broader composed acceptance. |
| `MJ-REQ-155` | #156 | `PARTIAL` | 2026-12-20 | Yes | PR #1822's `test_pipeline_review_bridge_156.py` proves discovery → AI preview/evaluation → rules/shortlist → reviewed preparation → analytics, without form fill, validation, auto-submit/assisted confirmation, or tracking in the same continuous flow; no dedicated `docs/evidence/` file records PR #1822's combined run, and no explicit owner closure decision is recorded on #156. |
| `MJ-REQ-171` | #172 | `PARTIAL` | 2026-12-20 | Yes | The last comment on #172 (2026-12-20, PR #1828) explicitly states `#172 stays PARTIAL`: legacy files under unknown Chromium internals, persistent sign-in / original-profile readmission, and hosted/production validation remain open. No owner closure comment appears on #172. |
| `MJ-REQ-172` | #173 | `PARTIAL` | 2026-12-20 | Yes | `docs/security/web_request_boundary.md` (updated by PR #1827) explicitly states that remote authentication, authorization, HTTPS, and session-cookie attributes remain unverified by local fixtures and that `MJ-REQ-172` stays incomplete until all criteria have evidence. Replaced stale `"Not implemented or verified in current milestones"` prefix in matrix note. |

## Closed `NOT_PLANNED` source adapters kept non-`PASS` (10)

All 10 were intentionally closed `NOT_PLANNED` on 2026-12-24 per Dylan's answer on Orca item 93. Do not reopen unless a provider publishes a permitted collection route. Each entry now links its evaluation file in `docs/evidence/`.

| Req ID | Issue | Matrix Status Kept | Linked Evaluation Evidence |
| --- | --- | --- | --- |
| `MJ-REQ-017.S03` | #304 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-s03-wellfound-evaluation.json` |
| `MJ-REQ-017.S04` | #305 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-s04-hiringcafe-evaluation.json` |
| `MJ-REQ-017.S05` | #306 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-s05-workingnomads-evaluation.json` |
| `MJ-REQ-017.S06` | #307 | `PARTIAL` | `docs/evidence/2026-12-23-mj-req-017-s06-remoterocketship-evaluation.json` (+ existing) |
| `MJ-REQ-017.S09` | #310 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-s09-builtin-evaluation.json` |
| `MJ-REQ-017.F01` | #311 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-f01-linkedin-evaluation.json` |
| `MJ-REQ-017.F02` | #312 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-f02-indeed-evaluation.json` |
| `MJ-REQ-017.F03` | #313 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-f03-ziprecruiter-evaluation.json` |
| `MJ-REQ-017.F04` | #314 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-f04-glassdoor-evaluation.json` |
| `MJ-REQ-017.F05` | #315 | `NOT_RUN` | `docs/evidence/2026-12-23-mj-req-017-f05-monster-evaluation.json` |

## Out of scope: `planning/REFERENCE_GAP_MATRIX.json`

Separate authority `planning/REFERENCE_GAP_MATRIX.json` was left untouched (task scope is `planning/CAPABILITY_MATRIX.json`). For awareness, 10 closed issues are also non-`PASS` there: `MJ-REF-022` (#392, `NOT_RUN`), `MJ-REF-033` (#403, `PARTIAL`), `MJ-REF-035` (#405, `PARTIAL`, `NOT_PLANNED`), `MJ-REF-041` (#424, `PARTIAL`), `MJ-REF-046` (#457, `PARTIAL`), `MJ-REF-047` (#458, `PARTIAL`), `MJ-REF-053` (#464, `NOT_RUN`), `MJ-REF-055` (#466, `PARTIAL`), `MJ-REF-058` (#469, `PARTIAL`), `MJ-REF-059` (#470, `NOT_RUN`).
