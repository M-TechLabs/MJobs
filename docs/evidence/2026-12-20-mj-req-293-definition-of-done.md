# MJ-REQ-293 Definition of Done evidence audit

**Recorded:** 2026-12-20
**Audited revision:** `a498343fc` (`origin/main`)
**Requirement / issue:** MJ-REQ-293 / [#294](https://github.com/M-TechLabs/MJobs/issues/294)
**Disposition:** **PARTIAL**. The product has substantial protected, synthetic workflow evidence, but the complete workflow contract is not demonstrated coherently end to end. Keep #294 open.

This audit treats test and PR evidence as proof only for its named scope. A merged implementation or passing unit suite does not establish the whole product workflow. The issue’s controlled-test language does not authorize real employer submissions; none are claimed here.

## Workflow evidence

| Workflow criterion | Status | Evidence and boundary |
|---|---|---|
| Multi-source discovery | PARTIAL | The protected MJ-REQ-292 journey in PR [#1094](https://github.com/M-TechLabs/MJobs/pull/1094) reported 59/60 observed; acceptance was subsequently recorded in [#1115](https://github.com/M-TechLabs/MJobs/pull/1115). Separate source and employer slices exist, but that is not proof of this entire DoD chain. |
| Automatic company career-site discovery | PARTIAL | PR [#725](https://github.com/M-TechLabs/MJobs/pull/725) (integrated as `2c0940c`) verifies following official career candidates and retaining first-party provenance. No evidence here establishes automatic discovery for the full workflow across the supported source population. |
| ATS detection | PARTIAL | PR [#973](https://github.com/M-TechLabs/MJobs/pull/973), merge `702fc765`, connects guarded onboarding, native ATS review and recovery. PR [#1053](https://github.com/M-TechLabs/MJobs/pull/1053), merge `9298ae65`, exposes synthetic native mock ATS scenarios to Compose. This is controlled fixture coverage, not broad live-provider qualification. |
| Direct employer monitoring | PARTIAL | Employer enrollment and source slices are represented in the guarded #292 evidence and PR #973; the #292 integrated journey was 59/60 observed in PR #1094. Complete recurring employer monitoring with the entire DoD chain is not established. |
| Normalization | PARTIAL | PR [#734](https://github.com/M-TechLabs/MJobs/pull/734), merge `9feaabb1`, tests normalization of relative posting dates at source intake. This proves a bounded normalization behavior, not complete cross-source normalization. |
| Deduplication | PARTIAL | The guarded #292 evidence in PRs #1094/#1115 covers portions of canonicalization and duplicate handling. No single passing current-revision end-to-end receipt proves all source and employer duplicates through the complete workflow. |
| Search and filtering | PARTIAL | The guarded #292 journey and PR [#1110](https://github.com/M-TechLabs/MJobs/pull/1110) include matching/sort behavior; scoped search and filter coverage does not prove the full discovery-to-application workflow. |
| Matching | PARTIAL | PR #1110 verifies match sorting within the guarded journey. This is scoped evidence, not a full end-to-end DoD result. |
| Resume tailoring | PARTIAL | PR [#768](https://github.com/M-TechLabs/MJobs/pull/768), merge `36228d90`, compares a tailored resume with its base. The available evidence records scoped tailoring behavior only. Whole workflow integration is not proven. |
| Cover letters | PARTIAL | Protected workflow evidence includes bounded cover-letter validation (see checkpoint `docs/evidence/2026-12-14-protected-workflow-checkpoint-1448-1455.json`). It does not establish complete generation, review and use across the DoD journey. |
| Answer bank | PARTIAL | Scoped answer policy and review evidence is present in the protected workflow checkpoint and merged slices. It does not establish full answer-bank coverage and complete application preparation as one passing workflow. |
| Application preparation | PARTIAL | Guarded application preparation and route slices exist, including PR #973. The current evidence does not show every preparation step succeeding as one complete journey. |
| Several real ATS adapters | PARTIAL | The application area has multiple provider-specific adapters and controlled mock ATS coverage (PR #1053); the cited #294 evidence does not qualify several real-provider adapters end to end. Real employer submission remains outside this evidence. |
| Review workflow | PARTIAL | PR #973 and targeted mock review slices exercise review and intervention paths. The overall browser evidence is not green, so this criterion cannot be promoted to whole-workflow PASS. |
| Submission confirmation in controlled tests | PARTIAL | PR [#1431](https://github.com/M-TechLabs/MJobs/pull/1431), merge `6dc46ff2`, records one consented synthetic confirmation and reopened readback. However, `docs/evidence/2026-12-13-mj-req-294-300-local-execution.json` records a later mounted mock journey with 5 passed and 1 failed: the confirmation attempt was blocked with `BROWSER_PROFILE_UNSAFE` before browser steps. No real submission is claimed. |
| Tracking | PARTIAL | The protected browser receipt `docs/evidence/2026-12-14-mj-req-293-fd68-local-browser-shard.json` records two repaired tracking/capture cases passing (2 Chromium and 4 Vitest tests). The containing inventory had five failures, and later shards were incomplete. |
| Recovery | PARTIAL | Several guarded restart/reopen and receipt-reconciliation slices exist, including PR #1431. Recovery is not shown passing across the entire workflow or across all required runtime boundaries. |
| 24/7 scheduling | NOT_RUN | No cited evidence demonstrates sustained 24/7 scheduler operation as part of this complete workflow. Unit behavior or a scheduled-job fixture alone would not prove this criterion. |
| Docker persistence | PARTIAL | PR #1053 adds synthetic mock ATS scenarios to Compose, and narrower persistence/reopen fixtures exist. The DoD evidence does not show a passing full Compose persistence and recovery journey. |

## Exact test evidence and limits

- **Windows unit suite: scoped PASS.** `docs/evidence/2026-12-14-mj-req-293-protected-windows-unit.json` records commit `6663f046a37ba93e5adfba6fcac05bc35c853c65`, Windows / Python 3.12.10, `tests/unit`, exit 0, 9,564 passed, 8,560 passing subtests, 60 skipped, zero failures/errors. The recorded argv was `python.exe -B <pinned-loopback-wrapper> -q -p no:cacheprovider -o addopts= --junitxml=<private-receipt> tests/unit`. PR [#1542](https://github.com/M-TechLabs/MJobs/pull/1542) merged this record as `cda5898e2f3e6f37e2a98c7f596eb52ba133c1e7`.
- **Later unit repair: merged, not a substitute for workflow acceptance.** PR [#1679](https://github.com/M-TechLabs/MJobs/pull/1679), merge `1a1ebda2fcf52e8238a8416477a500cb7400bdb4`, fixed main unit failures involving HTTP cancellation order and stale expectations. It does not provide full runtime / browser / Compose DoD coverage.
- **Browser inventory: PARTIAL/FAIL.** `docs/evidence/2026-12-14-mj-req-293-fd68-local-browser-shard.json` records the first local Chromium inventory failing (83 passed, 5 failures, 1 skip); a second inventory timed out with no terminal JUnit and two other shards were not run. Two subsequent fixture regressions passed (2 Chromium cases and 4 Vitest cases), but the receipt explicitly says the complete suite remains red.
- **Guarded mock journey: PARTIAL/FAIL.** `docs/evidence/2026-12-13-mj-req-294-300-local-execution.json` records command `python -m pytest -q -ra --tb=short -o faulthandler_timeout=40 --junitxml=<private-receipt> tests/browser/test_full_application_e2e_213.py tests/integration/test_product_outcome_sustain_300.py tests/integration/test_source_ats_failure_continuity.py` at `6bf46c44a522f08d55a2ded56a1199085ac42f7c`: five passed, one failed, zero skipped. A consented mock confirmation was blocked before browser steps. PR #1431 later demonstrates one bounded synthetic confirmation/reopen slice, not a clean full journey.
- **Not run / not established by these receipts:** full PostgreSQL/Redis integration matrix, complete browser and Linux release matrix, deployment/operator attestations, live provider acceptance, sustained 24/7 operation, and the full Docker persistence journey. These remain **NOT_RUN** or unproven; no hosted result is inferred from local evidence.

## Decision

Do not close #294. Keep the requirement **PARTIAL** until a coherent, passing end-to-end controlled workflow covers every listed criterion and the known red/incomplete browser and runtime gaps are reconciled. The shared canonical acceptance records were not edited by this report.
