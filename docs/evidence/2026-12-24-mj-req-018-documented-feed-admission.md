# MJ-REQ-018: documented-feed verification/admission and provider strategy tests

Date: 2026-12-24 UTC. Requirement: issue #19 / MJ-REQ-018. Base: `b1ab9da6468c22c921dc48e6df03b6e6f2a479c9`. Source/test revision validated below: `3ded157a2dfb362c9cdf9ffa77c0b13d57097db9` (this evidence document is the only change after that revision; the PR body records the final pushed head).

## Scope delivered

- `services/company_discovery/endpoints.py` adds bounded documented-feed verification and admission:
  - `machine_readable_job_endpoints` still records a format declaration as unverified evidence at markup-discovery time; a `<link rel="alternate">` title never verifies itself.
  - `verify_documented_feed` checks the explicit same-origin declaration (page URL, declared feed media type, consistent basis and strategy), the observed response media type family, the bounded parsed feed representation (JSON Feed, RSS or Atom root matching the declaration), and same-origin final URL when supplied.
  - `documented_feed_admission` returns a copy with truthful persisted provenance: `endpoint_documentation_verified` is true only when every check passes, and `verification` records status, basis, observed media type/format, precedence tier/order and fixed reason codes.
  - Unverified or mislabeled feeds remain admissible only at the lower `RSS_ATOM` (3) or `PUBLIC_STRUCTURED_JSON` (4) tier, never as `DOCUMENTED_PUBLIC_FEED` (2). No browser is used for clean structured endpoints.
- `services/company_discovery/flywheel.py` verifies each discovered declared feed against the actual bounded fetch response and persists the admitted `feed_declaration` in the existing `COMPANY_SOURCE_DISCOVERED` audit payload (no schema or migration change).
- `services/discovery/sources/contract.py` documents the MJ-REQ-018 ladder and maps the implemented automatic strategies (`API` = 1, `FEED` = 3, `PUBLIC_JSON` = 4, `PUBLIC_HTML` = 5, `BROWSER` = 6) while manual/assisted/disabled strategies remain unmapped.
- Tests added/updated with synthetic fixtures only:
  - `tests/unit/test_documented_feed_admission_018.py` (verification happy paths, media-type/format mismatches, tampered declarations, cross-origin final URLs, purity, contract ladder).
  - `tests/integration/test_mj_req_018_documented_feed_provider_strategy.py` (database-reopen readback for a verified documented feed, lower-tier admission for a mislabeled feed, and a synthetic provider strategy collection matrix for greenhouse, lever, wwr, remotive, remoteok, arbeitnow, usajobs, yubhub and testedrecruits without browser construction; manual/browser declarations checked separately).
  - `tests/integration/test_mj_req_018_strategy_precedence.py` (existing precedence suite updated so the declared JSON Feed response now records verified documentation provenance).

## Truthfulness and safety boundaries

- "Verified" is limited to the employer page's explicit same-origin feed declaration agreeing with the observed bounded response media type and parsed feed format. It does not review an external documentation page, does not prove live provider availability or terms, and does not promote canonical acceptance.
- OCR is intentionally left out: no OCR backend was installed, invoked, simulated, or claimed; no external service was called. No browser/GUI process, live provider network call, application submission, or container was started.
- All fixtures are synthetic URLs, payloads and in-memory transports. The working tree remained free of secrets and personal data.

## Commands executed on `3ded157a2dfb362c9cdf9ffa77c0b13d57097db9`

Interpreter: `H:\DEV\MJobs\.venv\Scripts\python.exe`.

```text
-m pytest -q tests/unit/test_documented_feed_admission_018.py tests/integration/test_mj_req_018_documented_feed_provider_strategy.py tests/integration/test_mj_req_018_strategy_precedence.py tests/unit/test_company_job_endpoints.py tests/unit/test_company_source_choice_019.py tests/unit/test_source_adapter_contract_223.py tests/unit/test_source_adapter_contract_sustain_223.py tests/integration/test_public_company_discovery.py tests/integration/test_company_discovery.py tests/integration/test_company_career_candidates.py tests/unit/test_source_strategy_admission.py tests/unit/test_company_source_capabilities.py tests/unit/test_company_ats_provider_contracts.py --tb=short
```

Result: **240 passed, 131 subtests passed** (zero failed, zero skipped) in 68.15s.

Also passed on the same revision: `py_compile` for changed Python files, `python -m tools.verification.catalogue`, `python -m tools.verification.progress validate`, `git diff --check`, and `python -m tools.verification.commit_provenance --commit 3ded157a2dfb362c9cdf9ffa77c0b13d57097db9` (provenance complete for 6 source files).

## NOT_RUN / remaining gaps

- NOT_RUN: live provider/network verification, arbitrary external endpoint documentation review, full repository unit suite, PostgreSQL/Redis and browser/Chromium suites, hosted `CI / required`, independent non-author exact-head review, deployment, and any OCR runtime or OCR fallback tests (environment-blocked; explicitly excluded from this task).
- MJ-REQ-018 remains PARTIAL and issue #19 remains open; this slice uses `Refs #19` only. Canonical acceptance matrices were not changed; coordinator/single-writer owns any acceptance reconciliation and closure.
