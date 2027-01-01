# MJ-REQ-294 / #295 row provenance supplement (2026-12-26)

Supplemental dated evidence for the local two-commit candidate series. This
file supplements and does not rewrite
`docs/evidence/2026-12-24-mj-req-294-deliverables-acceptance.json`. It records
candidate-only row dispositions; it does not change canonical indexes or
matrices, guards, tools, tests, product source, other manifest rows, issues or
PRs. `#295` remains OPEN/PARTIAL.

## Candidate identity and counts

- Exact tested protected source: `e35a5610b0bd4492066a10ce5c0d396f96056193`
  (`origin/main` at test time).
- Tested manifest commit: `db27824c5e1d08e58876dd652f7ec8d20ed4d21f` (parent
  `e35a5610b0bd4492066a10ce5c0d396f96056193`). It changes only rows
  `2, 14, 16, 19, 22, 40, 54, 62` in
  `planning/acceptance/MJ-REQ-294-deliverables.json`.
- Parent/base manifest blob at `e35a5610b`:
  `5017fd7f7791cbb659a8e75f8d15863321f2e836`.
- Candidate manifest blob at `db27824c5`, preserved unchanged by this child
  commit that adds only this evidence file:
  `91c15c615c61daa451d2e0dd2023b351b44edea4`.
- Candidate-only manifest dispositions derived by
  `python -m tools.verification.deliverables` on the tested source and
  manifest: **PASS=26, PARTIAL=44, NOT_RUN=0** (parent manifest was PASS=20,
  PARTIAL=50, NOT_RUN=0). These are candidate row-record counts only, not
  canonical acceptance or global progress. Canonical
  `planning/CAPABILITY_MATRIX.json` blob
  `5ae5e546e5827ddb669c4c7026efb4d73dfa9da2` is unchanged at PASS=325,
  PARTIAL=27, NOT_RUN=14, overall PARTIAL; no broad promotion or issue closure
  is claimed.
- Prior dated `#295` evidence record is preserved unchanged:
  `docs/evidence/2026-12-24-mj-req-294-deliverables-acceptance.json`
  (blob `0583078aba720afde8bcbabac5f083272cd5b7ef`) retains its historical
  `tested_source.base_revision`
  `584fc25e4e8bc8f5852c0ac83a766e1b5deb6ada` and `accepted_count = 20`.
  Its unproven-deliverable list and limitations describe that earlier
  revision and are not rewritten here.
- Prior tracked references remain readable and unchanged:
  `docs/evidence/2026-12-13-mj-req-294-deliverable-crosswalk.json` (blob
  `bd65ae71be44f2109efea51cedc4b2056395a115`) and
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md` (blob
  `7718bbad3044d83880e527573e7774a1f5f00650`).

## Independent pinned receipt

Receipt `ctx_2fec71202403` (task `task_01cef7c09a90`) independently reviewed
manifest commit `db27824c5e1d08e58876dd652f7ec8d20ed4d21f` with a
worktree-local pinned environment of **Python 3.12.10 / pytest 9.0.3** (from
`.github/test-requirements.txt`). It re-ran the literal manifest test suite
(`tests/unit/test_verification_deliverables_295.py`: 12 passed, 23 subtests)
and all eight bounded affected test groups sequentially, matching the
author's counts, and passed `tools.verification.deliverables`,
`tools.ci.check_repository`, `catalogue`, `progress validate`,
`progress_dashboard --check`, and `git diff --check`. It found the sole
blocker to be missing tracked supplemental provenance binding, supplied by
this file; it also confirmed clean merge compatibility with then-latest
protected main `65bfc9c23da0b01493f626bbbf0acc207d07ecfa`. No targeted suite
was repeated for this child evidence file.

## Per-row provenance and proof boundaries

| Row | Deliverable | Candidate disposition | Exact tested source | Base -> candidate manifest blob | Test blob(s) at `e35a5610b` | Independent pinned receipt `ctx_2fec71202403` result | Proof / pending boundary |
| ---: | --- | --- | --- | --- | --- | --- | --- |
| 2 | Architecture assessment | PASS (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/unit/test_repository_architecture_audit.py` `e7b953aa53bcbf056edbb65cd8da698c2aa7d3fa` | 11 passed | All mapped requirements are canonical PASS with tracked evidence; all mapped targeted nodes passed. |
| 14 | Domain-resolution system | PASS (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/unit/test_employer_domain_precedence.py` `a747debb125dd7a7341848435081270e2c1b9edb`; `tests/integration/test_official_domain_acquisition.py` `fd153cba86ae6dd8192225e9c9d89c0cdad606a5` | 34 passed, 87 subtests | All mapped requirements are canonical PASS with tracked evidence; all mapped targeted nodes passed. |
| 16 | ATS detector | PASS (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/unit/test_ats_detection.py` `7d7a52fc2eba239a705c966e63405832b512ae6b`; `tests/unit/test_ats_detection_signals_064.py` `b56ab85dcdf2847fbc3e6ee36d867f4e73ff77cb` | 49 passed, 271 subtests | All mapped requirements are canonical PASS with tracked evidence; all mapped targeted nodes passed. |
| 19 | Direct employer monitoring | PASS (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/integration/test_company_source_monitoring.py` `d5214f454e28b5370521aa14e3330eaae99fb659`; `tests/integration/test_first_party_only_discovery.py` `9b46bbbdcf565b83081fd99fb2c26bb7a2768c11` | 21 passed, 3 subtests | All mapped requirements are canonical PASS with tracked evidence; all mapped targeted nodes passed. |
| 22 | Multi-source posting model | PASS (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/integration/test_source_relationship_graph.py` `d6cc54dc98b735bc24484685283c4e894309e2ce` | 3 passed | All mapped requirements are canonical PASS with tracked evidence; all mapped targeted nodes passed. |
| 40 | Ashby application support where practical | PASS (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/unit/test_ashby_application_adapter.py` `89766464a57de603ab22355973cf6f3cbfd4b0fb`; `tests/integration/test_ashby_owned_dry_run_225.py` `a220ed9faea17a53df3f0610d1b054edbc6a5067` | 30 passed, 100 subtests | All mapped requirements are canonical PASS with tracked evidence; all mapped targeted nodes passed. |
| 54 | Company-source dashboard | PARTIAL (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/integration/test_company_source_view.py` `32e725250135cf36529718023a9f5c8ce7be0880` | 13 passed, 4 skipped, 2 subtests | Local SQLite/API subset passed. Pending not claimed: 4 PostgreSQL-only `CompanySourceCapabilityPostgresTests` were skipped because `MJOBS_TEST_POSTGRES_URL` is unset; exact-candidate PostgreSQL gate remains pending. |
| 62 | Integration tests | PARTIAL (candidate) | `e35a5610b0bd4492066a10ce5c0d396f96056193` | `5017fd7f7791cbb659a8e75f8d15863321f2e836` -> `91c15c615c61daa451d2e0dd2023b351b44edea4` | `tests/integration/test_company_discovery_rq_acceptance.py` `09ff64333a91d772771dc4297a4995cd88807e61` | 2 passed, 1 skipped, 6 subtests | Offline import/admission subset passed. Pending not claimed: `CompanyDiscoveryRealRQTests` transport skipped because it requires Linux and a disposable `MJOBS_REDIS_URL`; hosted CI/PostgreSQL-Redis integration evidence remains pending on the exact candidate. |

## Prior canonical evidence paths per row

These are the prior evidence files recorded in
`planning/CAPABILITY_MATRIX.json` (blob
`5ae5e546e5827ddb669c4c7026efb4d73dfa9da2`) for each row's mapped
requirements; all were present and readable at the tested source.

- Row 2: `docs/evidence/2026-09-30-architecture-stack-reconciliation.json`,
  `docs/evidence/2026-10-16-primary-product-architecture.json`,
  `docs/evidence/2026-10-18-acceptance-adjudication.json`,
  `docs/evidence/2026-10-18-acceptance-status-correction.json`,
  `docs/evidence/2026-11-01-pro-p1-delivery.json`,
  `docs/evidence/2026-11-01-pro-p1/criteria.json`,
  `docs/evidence/2026-12-20-mj-req-298-local-acceptance.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`.
- Row 14: `docs/evidence/2026-10-01-company-alias-domain-career-discovery.json`,
  `docs/evidence/2026-10-03-company-discovery-requests.json`,
  `docs/evidence/2026-10-03-public-company-discovery.json`,
  `docs/evidence/2026-10-09-official-domain-evidence-order.json`,
  `docs/evidence/2026-12-14-mj-req-060-structured-employer-observation.json`,
  `docs/evidence/2026-12-14-mj-req-060-structured-workspace-readback.json`,
  `docs/evidence/2026-12-14-protected-source-provenance-and-private-download.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`,
  `docs/evidence/finish-company-discovery/verification.md`.
- Row 16: `docs/evidence/2026-10-01-ats-detection-search.json`,
  `docs/evidence/2026-12-13-ats-d12-d21-detection-acceptance.json`,
  `docs/evidence/2026-12-13-protected-source-and-operation-verification.json`,
  `docs/evidence/2026-12-14-mj-req-064-fetched-ats-observation.json`,
  `docs/evidence/2026-12-14-mj-req-064-verify-typed-advisory.json`,
  `docs/evidence/2026-12-14-protected-source-provenance-and-private-download.json`,
  `docs/evidence/2026-12-21-mj-req-064-redirected-feed-policy.json`,
  `docs/evidence/2026-12-23-adp-recruiting-detection-acceptance.json`,
  `docs/evidence/2026-12-24-mj-req-064-refresh-discovery-endpoint-observation.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`.
- Row 19: `docs/evidence/2026-10-01-company-discovery-core.json`,
  `docs/evidence/2026-10-02-company-machine-readable-feeds.json`,
  `docs/evidence/2026-10-02-company-source-watch-and-priority.json`,
  `docs/evidence/2026-10-03-public-company-discovery.json`,
  `docs/evidence/2026-10-04-company-source-monitoring.json`,
  `docs/evidence/2026-12-13-mj-req-072-immediate-employer-enumeration.json`,
  `docs/evidence/2026-12-13-mj-req-073-employer-only-discovery.json`,
  `docs/evidence/2026-12-13-protected-partial-workflow-slices.json`,
  `docs/evidence/2026-12-22-mj-req-074-profile-priority-restart.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`,
  `docs/evidence/finish-company-discovery/verification.md`.
- Row 22: `docs/evidence/2026-10-01-canonical-job-provenance.json`,
  `docs/evidence/2026-10-01-multi-route-provenance.json`,
  `docs/evidence/2026-10-02-company-source-confidence-and-view.json`,
  `docs/evidence/2026-12-13-protected-local-continuation.json`,
  `docs/evidence/2026-12-13-protected-partial-workflow-slices.json`,
  `docs/evidence/2026-12-14-mj-req-079-verified-domain-lineage.json`,
  `docs/evidence/2026-12-14-protected-source-provenance-and-private-download.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`.
- Row 40: `docs/evidence/2026-11-01-mock-environments-backup-diagnostics.json`,
  `docs/evidence/2026-11-01-prepared-contact-answer-revocation.json`,
  `docs/evidence/2026-11-01-pro-reliability-delivery.json`,
  `docs/evidence/2026-11-01-pro-reliability/criteria.json`,
  `docs/evidence/2026-11-01-pro-reliability/pr-879-protected-merge.json`,
  `docs/evidence/2026-11-03-webpro-1e2ff1-cohort/source-execution.json`,
  `docs/evidence/2026-11-03-webpro-642e4b-workday-contract/review.json`,
  `docs/evidence/2026-11-03-webpro-642e4b-workday-contract/source-execution.json`,
  `docs/evidence/2026-12-13-mj-req-224-owned-ashby-dry-run.json`,
  `docs/evidence/2026-12-13-mj-req-224-recruitee-validation.json`,
  `docs/evidence/2026-12-13-protected-local-workflow-evidence.json`,
  `docs/evidence/2026-12-13-protected-partial-workflow-slices.json`,
  `docs/evidence/2026-12-13-verified-lever-controlled-adapter.json`,
  `docs/evidence/2026-12-13-verified-mock-attempt-admission.json`,
  `docs/evidence/2026-12-14-company-and-controlled-workflow-verification.json`,
  `docs/evidence/2026-12-14-protected-pipeline-and-guard-evidence.json`,
  `docs/evidence/2026-12-23-mj-req-122-a03-ashby-application-adapter.json`,
  `docs/evidence/2026-12-25-acceptance-records-126-143-385-150-154-402.md`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`,
  `docs/evidence/2026-12-25-mj-req-224-scope-amendment.md`.
- Row 54: `docs/evidence/2026-10-02-company-source-confidence-and-view.json`,
  `docs/evidence/2026-10-02-company-source-watch-and-priority.json`,
  `docs/evidence/2026-12-13-mj-req-182-company-health.json`,
  `docs/evidence/2026-12-13-protected-local-continuation.json`,
  `docs/evidence/2026-12-13-protected-local-workflow-evidence.json`,
  `docs/evidence/2026-12-13-protected-partial-workflow-slices.json`,
  `docs/evidence/2026-12-14-company-and-controlled-workflow-verification.json`,
  `docs/evidence/2026-12-14-mj-req-079-verified-domain-lineage.json`,
  `docs/evidence/2026-12-14-mj-req-081-company-sources.json`,
  `docs/evidence/2026-12-14-protected-source-provenance-and-private-download.json`,
  `docs/evidence/2026-12-22-mj-req-074-profile-priority-restart.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`.
- Row 62: `docs/evidence/2026-10-13-route-attempt-concurrency.md`,
  `docs/evidence/2026-11-01-mock-environments-backup-diagnostics.json`,
  `docs/evidence/2026-11-01-prepared-contact-answer-revocation.json`,
  `docs/evidence/2026-11-01-pro-p1-delivery.json`,
  `docs/evidence/2026-11-01-pro-p1/criteria.json`,
  `docs/evidence/2026-11-01-pro-reliability-delivery.json`,
  `docs/evidence/2026-11-01-pro-reliability/criteria.json`,
  `docs/evidence/2026-11-01-pro-reliability/pr-879-protected-merge.json`,
  `docs/evidence/2026-11-03-webpro-1e2ff1-cohort/source-execution.json`,
  `docs/evidence/2026-11-03-webpro-642e4b-workday-contract/review.json`,
  `docs/evidence/2026-11-03-webpro-642e4b-workday-contract/source-execution.json`,
  `docs/evidence/2026-12-13-mj-req-224-owned-ashby-dry-run.json`,
  `docs/evidence/2026-12-13-mj-req-224-recruitee-validation.json`,
  `docs/evidence/2026-12-13-protected-local-workflow-evidence.json`,
  `docs/evidence/2026-12-13-protected-partial-workflow-slices.json`,
  `docs/evidence/2026-12-13-verified-lever-controlled-adapter.json`,
  `docs/evidence/2026-12-13-verified-mock-attempt-admission.json`,
  `docs/evidence/2026-12-14-company-and-controlled-workflow-verification.json`,
  `docs/evidence/2026-12-14-protected-pipeline-and-guard-evidence.json`,
  `docs/evidence/2026-12-25-capability-matrix-reconciliation.md`,
  `docs/evidence/2026-12-25-mj-req-224-scope-amendment.md`.

## Scope and non-acceptance boundary

This supplement binds only rows `2, 14, 16, 19, 22, 40, 54, 62` of the
candidate manifest to the tested source, manifest and test blobs, prior
evidence and independent receipt above. Rows `2, 14, 16, 19, 22, 40` are
candidate PASS only; rows `54, 62` remain PARTIAL because their skipped
PostgreSQL-only and Linux/Redis nodes are pending. No other row is promoted or
changed, no guard disposition is changed, no issue is closed or reopened, and
no publication, provider, hosted, Docker or real external submission check is
claimed. Real external application submission remains OFF.
