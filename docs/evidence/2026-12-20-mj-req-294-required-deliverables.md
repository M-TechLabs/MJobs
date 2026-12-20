# MJ-REQ-294 required-deliverables reconciliation

**Audited revision:** `a498343fc3e06873d8659590a6db9ac0025d4aa2` (branch base, 2026-12-20)
**Requirement:** MJ-REQ-294 / issue #295, from `docs/spec/areas/delivery_control.md` §294.
**Result:** **PARTIAL**. This is an evidence crosswalk, not proof that every named subsystem is complete. A code path establishes presence only; behavioral acceptance requires a scoped test or controlled run. Existing acceptance authority remains unchanged.

## Prior evidence and boundary

- PR [#1427](https://github.com/M-TechLabs/MJobs/pull/1427), merged as `7518e2de142d536312cd7bea1be086a81905a45c`, recorded the 70-item crosswalk and initial Windows journey. Its exact receipt was `AF2618EA247B58F79CDEC2CF52A6FAD4557BA4A343D1E341D7E12BA72CDE27AF`: 5 passed, 1 failed, 0 skipped; confirmation stopped with `BROWSER_PROFILE_UNSAFE` before browser steps.
- PR [#1430](https://github.com/M-TechLabs/MJobs/pull/1430), merged as `a622494d3d511cf8cbffa92c4ff36036e5c48844`, verified encrypted session isolation in controlled Windows Chromium fixtures (20 cases, 36 subtests passed; 4 platform skips). It does not prove persistent-profile restart/key persistence or external sign-in.
- PR [#1431](https://github.com/M-TechLabs/MJobs/pull/1431), merged as `6dc46ff2617cb938aca7f0500cd1012d9f18e3a9`, verified the explicit-consent synthetic journey through one mock confirmation and receipt readback after reopening SQLite: 16 cases, 8 subtests passed, 0 skips; JUnit SHA-256 `D4D7DA92C718B07C05907DDAB514063BEFDC0FA6E12731E87297B8C83F3489A5`.
- Current source-of-record artifacts are `docs/evidence/2026-12-13-mj-req-294-deliverable-crosswalk.json` and `docs/evidence/2026-12-13-mj-req-294-300-local-execution.json`. The latter explicitly leaves hosted CI and Compose NOT_RUN, and broad delivery acceptance PARTIAL. Its protected test commands are historical evidence, not a run on this audit branch.

## Item crosswalk

Status is **PARTIAL** where implementation/evidence is present but the full deliverable's acceptance is not established by this audit. **NOT_RUN** means the requested scope lacks an executed proof in the supplied/current evidence; it does not claim the code is absent.

| # | Required deliverable | Repository evidence / verification locator | Status and remaining proof |
|---:|---|---|---|
| 1 | Workspace assessment | `docs/evidence/2026-12-13-mj-req-294-300-local-execution.json`; PR #1427 exact-base review | PARTIAL — historical assessment, not a fresh full workspace acceptance. |
| 2 | Architecture assessment | `docs/spec/areas/delivery_control.md` §§290–300; `docs/REPO_MAP.md` | PARTIAL — architecture exists; complete architecture-to-requirement review not evidenced. |
| 3 | Complete backend | `services/`; backend routes and service tests under `tests/unit/`, `tests/integration/` | PARTIAL — repository-wide backend completeness not proven by a single scoped run. |
| 4 | Complete frontend | `apps/web/`; browser tests under `tests/browser/` | PARTIAL — complete workflow/browser acceptance remains broader than #1431. |
| 5 | PostgreSQL schema | `migrations/`; database integration tests under `tests/integration/` | PARTIAL — schema exists; full deployment schema acceptance NOT_RUN here. |
| 6 | Migrations | `migrations/`; migration verification in `tests/` | PARTIAL — full migration-chain execution on this audit revision NOT_RUN. |
| 7 | Durable background worker system | `workers/`; #1431 evidence references `workers/tasks.py` | PARTIAL — synthetic task path exercised; crash/recovery and broad durability remain open. |
| 8 | Scheduler | `workers/`; scheduler tests under `tests/` | PARTIAL — restart/resumption acceptance NOT_RUN in cited evidence. |
| 9 | Search profiles | `services/matching/`; tests under `tests/unit/` | PARTIAL — CRUD and end-to-end search profile acceptance not reconciled here. |
| 10 | Global source abstraction | `services/` source and normalization modules; `tests/integration/test_source_ats_failure_continuity.py` | PARTIAL — failure continuity has prior protected evidence; full abstraction acceptance not proven. |
| 11 | Several working job-source adapters | source adapter implementations under `services/`; adapter tests under `tests/` | PARTIAL — per-provider current success evidence not assembled here. |
| 12 | Company identity system | company services and `tests/integration/test_aggregator_company_identity.py` | PARTIAL — scoped identity tests exist; complete production workflow not proven. |
| 13 | Company alias system | company identity service/tests, including `tests/integration/test_aggregator_company_identity.py` | PARTIAL — complete alias lifecycle acceptance not reconciled. |
| 14 | Domain-resolution system | domain/discovery services and acceptance tests under `tests/` | PARTIAL — full resolution provider coverage not reconciled. |
| 15 | Automatic career-site discovery | company discovery services and `tests/integration/test_product_outcome_sustain_300.py` historical receipt | PARTIAL — synthetic discovery passed historically; broad provider acceptance open. |
| 16 | ATS detector | ATS detection services and `tests/unit/test_adp_recruiting_detection_contract.py` | PARTIAL — all detector/provider outcomes not reconciled. |
| 17 | ATS tenant model | ATS/company persistence models and migrations | PARTIAL — restart and full tenant lifecycle proof not assembled. |
| 18 | Automatic CompanyJobSource enrollment | company discovery/enrollment services; product-outcome test in #1427 receipt | PARTIAL — synthetic enrollment passed; full automatic enrollment boundary not proven. |
| 19 | Direct employer monitoring | company-source services; `tests/integration/test_product_outcome_sustain_300.py` | PARTIAL — one synthetic journey; continuous monitoring recovery NOT_RUN. |
| 20 | Job normalization | `services/normalization/jobs.py`; normalization tests under `tests/` | PARTIAL — full provider corpus/result not included in this reconciliation. |
| 21 | Canonical job model | job models/services and migrations | PARTIAL — source-level presence; complete lifecycle proof not assembled. |
| 22 | Multi-source posting model | posting/source persistence and deduplication tests | PARTIAL — durable multi-source restart acceptance not shown here. |
| 23 | Application-route model | route services/models; route tests under `tests/` | PARTIAL — full route selection/dedupe acceptance not reconciled. |
| 24 | Deduplication engine | deduplication services and tests under `tests/` | PARTIAL — full cross-provider and route behavior proof not assembled. |
| 25 | Full-text search | search services and API tests under `tests/` | PARTIAL — indexed query behavior and deployment acceptance not run here. |
| 26 | Advanced filters | search/filter services and tests under `tests/` | PARTIAL — complete filter matrix not evidenced. |
| 27 | Match scoring | `services/matching/engine.py`; matching tests under `tests/` | PARTIAL — score behavior exists; full acceptance matrix not reconciled. |
| 28 | Match explanations | `services/matching/explainable_breakdown.py`; tests under `tests/` | PARTIAL — full explanation correctness matrix not reconciled. |
| 29 | Career-profile system | profile services/models and tests under `tests/` | PARTIAL — full profile persistence/restart workflow not shown by this issue's receipts. |
| 30 | Resume import | document/profile services and import tests under `tests/` | PARTIAL — formats and error cases not reconciled. |
| 31 | Career fact validation | fact review services; verification tests under `tests/` | PARTIAL — full factuality acceptance not evidenced in #1431. |
| 32 | Document library | document services/models and tests under `tests/` | PARTIAL — complete lifecycle/restart proof not reconciled. |
| 33 | Tailored resume engine | document generation services and tests under `tests/` | PARTIAL — generated artifact and truth checks not reconciled here. |
| 34 | Cover-letter engine | cover-letter services; PR #1425 scope recorded in local execution evidence | PARTIAL — approved employer context preview/reprepare is narrower than complete engine acceptance. |
| 35 | Answer bank | answer services and application tests under `tests/` | PARTIAL — full review/reuse workflow not evidenced here. |
| 36 | AI provider abstraction | provider services/configuration and tests under `tests/` | PARTIAL — complete provider/error/cost boundary proof not reconciled. |
| 37 | Application adapter architecture | `services/applications/`; #1431 guarded fixture evidence | PARTIAL — mock adapter journey proven; full adapter architecture acceptance open. |
| 38 | Greenhouse application support | Greenhouse adapter and provider tests under `tests/` | PARTIAL — real-provider end-to-end acceptance NOT_RUN. |
| 39 | Lever application support | Lever adapter and provider tests under `tests/` | PARTIAL — real-provider end-to-end acceptance NOT_RUN. |
| 40 | Ashby application support where practical | Ashby adapter/detection and tests under `tests/` | PARTIAL — practical support scope and end-to-end proof not reconciled. |
| 41 | Generic form automation | application/browser services and browser tests | PARTIAL — complete field/validation matrix not evidenced by mock-only journey. |
| 42 | Persistent browser profiles | `services/applications/browser_profiles.py`; PR #1430 and #1431 | PARTIAL — encrypted fixture isolation passes; ordinary persistent-profile readmission remains explicitly open. |
| 43 | Application state machine | application services/models; #1431 guarded journey | PARTIAL — tested mock path transitions only; complete transition/recovery matrix open. |
| 44 | Application idempotency | application services and idempotency tests under `tests/` | PARTIAL — one synthetic confirmation is not full duplicate/concurrency proof. |
| 45 | Review queue | review/application services and tests under `tests/` | PARTIAL — full queue lifecycle acceptance not reconciled. |
| 46 | CAPTCHA/manual-intervention workflow | application intervention services and browser tests | PARTIAL — broader pause/resume and external challenge cases NOT_RUN. |
| 47 | Application tracker | `services/tracking/applications.py`; #1431 receipt readback | PARTIAL — one receipt readback proven; full tracker workflow not proven. |
| 48 | Automation rules | automation policy/services and tests under `tests/` | PARTIAL — complete rule evaluation/negative controls not reconciled. |
| 49 | Application limits | application policy/configuration and tests under `tests/` | PARTIAL — full limit and boundary matrix not reconciled. |
| 50 | Global automation controls | automation controls and tests under `tests/` | PARTIAL — broad control matrix not established by fixture-only journey. |
| 51 | Audit logs | audit services and tests under `tests/` | PARTIAL — end-to-end audit completeness not reconciled. |
| 52 | Diagnostics | diagnostic services; PR #1426 scope in local execution record | PARTIAL — bounded receipt read/rerun path exists; full diagnostics acceptance open. |
| 53 | Source-health dashboard | source health services and web/API tests | PARTIAL — complete dashboard behavior not reconciled. |
| 54 | Company-source dashboard | company-source services and web/API tests | PARTIAL — complete dashboard behavior not reconciled. |
| 55 | Worker health | worker/runtime health services and tests | PARTIAL — full worker restart/health acceptance NOT_RUN. |
| 56 | Basic analytics | analytics services and tests | PARTIAL — metric correctness/scope not reconciled. |
| 57 | Backup tooling | backup utilities and tests under `tools/` / `tests/` | PARTIAL — backup execution and integrity proof not included. |
| 58 | Restore procedure | `docs/USER_TESTING.md` and restore/recovery tooling | PARTIAL — an application SQLite receipt reopening is not a full backup restore test. |
| 59 | Docker Compose | Compose files and `docs/USER_TESTING.md` | NOT_RUN — prior record explicitly says Compose validation remains outstanding. |
| 60 | Health checks | Compose/service health definitions and tests | PARTIAL — complete deployed health check proof NOT_RUN. |
| 61 | Unit tests | `tests/unit/`; exact PR #1431 focused run is listed above | PARTIAL — focused historical tests passed, but no full unit suite was run for this audit. |
| 62 | Integration tests | `tests/integration/`; #1431 focused suite listed above | PARTIAL — scoped tests passed; full integration suite NOT_RUN. |
| 63 | Browser tests | `tests/browser/test_full_application_e2e_encrypted_session_295.py`; #1431 receipt | PARTIAL — guarded fixture passed; broad browser acceptance NOT_RUN. |
| 64 | Mock aggregator | mock/source fixtures and tests under `tests/` | PARTIAL — no complete mock-aggregator acceptance receipt cited. |
| 65 | Mock company website | synthetic loopback employer in #1431 fixture; corresponding browser test | PARTIAL — one controlled journey passed; full company-site behavior not proven. |
| 66 | Mock ATS | `services/applications/mock_adapter.py`; encrypted fixture test | PARTIAL — consented single confirmation and receipt reopen proven; broader ATS matrix open. |
| 67 | Complete end-to-end CI test | `.github/workflows/` and local execution record | NOT_RUN — hosted workflow explicitly NOT_RUN; no complete end-to-end CI evidence. |
| 68 | Documentation | `docs/`, including `docs/USER_TESTING.md` and this reconciliation | PARTIAL — required implementation report and deployment guidance are not complete acceptance evidence. |
| 69 | Verification utility | `tools/verification/`; verification tests under `tests/` | PARTIAL — utilities exist; full requirement-specific utility result not established. |
| 70 | Final implementation report | This report maps all 70 items; source requirement is `docs/spec/areas/delivery_control.md` §295 | PARTIAL — reports current evidence and gaps, but the implementation is not complete. |

## Remaining criteria

1. Demonstrate the ordinary Windows persistent-profile readmission workflow, including its restart/recovery boundary; #1430/#1431 only prove controlled fixture behavior and preserve the default refusal control.
2. Execute and record applicable guarded Compose/deployment validation and the complete end-to-end CI acceptance on the exact candidate revision. Existing record marks both NOT_RUN.
3. Close the remaining subsystem acceptance gaps in the item table with current, exact-revision evidence. A successful narrow mock journey cannot establish all 70 deliverables.

No issue closure is justified by this evidence. The honest aggregate remains **PARTIAL**.
