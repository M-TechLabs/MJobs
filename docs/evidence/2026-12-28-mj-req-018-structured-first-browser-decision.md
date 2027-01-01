# MJ-REQ-018 (#19): documented structured endpoint versus browser fallback decision

Date: 2026-12-28 UTC. Requirement: issue #19 / MJ-REQ-018.
Assignment: `task_2ff86bd0520e`, dispatch `ctx_249c99e81eac`, Orca session
`orca_session_id:c60b70f9-029c-473c-bada-04279144d9d3`.
Base candidate: `c90cb6d0a014fa2e704ddd369671bdc349fe8265` (protected main at task start).
Tested source/test revision: `7e3bdd08cd159d99e2c7b165f752f8235a334ca7`
(this evidence document and the task handoff JSON are the docs-only follow-up).

## Exact object verification and independence

- Workspace branch `MulattoTech/dsh-0430-19-finish` started clean at exact
  `c90cb6d0a014fa2e704ddd369671bdc349fe8265`, matching the assigned protected
  main object. The base object is authored by Dylan
  `<5900632+MulattoTech@users.noreply.github.com>` and merged by MulattoTech.
- I took no part in authorship of the base candidate under review. I authored
  the new local commit on this branch, which alters candidate bytes, so an
  independent non-author exact-head reviewer is required before publication.
- No old branch, remote ref, tag or exact base candidate was rewritten or
  deleted. The new local commit exists only on
  `MulattoTech/dsh-0430-19-finish`; no push, PR, remote metadata or GitHub job
  was performed.

## Scope delivered

- `services/discovery/sources/strategy_decision.py` adds a pure, fail-closed
  MJ-REQ-018 decision boundary:
  - `decide_source_collection` ranks observed candidates by the documented
    ladder: API (1), documented public feed (2), RSS/Atom (3), public structured
    JSON (4), structured HTML (5), browser rendering (6), accessibility/DOM (7).
  - A clean structured endpoint (rungs 1-5) always selects before an explicit
    or configured browser/accessibility fallback; its decision records
    `STRUCTURED_ENDPOINT_PRESENT` and marks browser fallback ineligible.
  - Without any structured candidate, browser fallback is selected only when
    no explicit browser/accessibility candidate exists and
    `configured_browser_fallback` matched the exact canonical origin in
    `MJOBS_BROWSER_COLLECTION_ORIGINS`. Missing, malformed, oversized,
    ambiguous, uppercase-tenant, non-loopback-HTTP or path-bearing
    configuration fails closed. OCR is never auto-selected.
  - Documented-feed tier 2 cannot be claimed without the explicit documented
    flag; malformed/misordered candidates raise fixed
    `SOURCE_STRATEGY_CANDIDATE_INVALID`; manual/assisted/disabled candidates
    are ignored rather than promoted.
- `services/company_discovery/flywheel.py` now routes feed precedence through
  the decision module:
  - Admitted feed ranking validates the existing verified/unverified admission
    tier and order through `feed_strategy_candidate` and
    `decide_source_collection` for retained-source and ordinary discovery
    winner selection.
  - Successful discovery results carry the exact `strategy_decision` payload,
    including whether a trusted browser fallback was configured and why it was
    bypassed or selected.
  - When no structured source succeeds and no ATS is detected, a configured
    exact-origin browser fallback yields fixed
    `COMPANY_BROWSER_FALLBACK_REQUIRED`; without it the existing
    `COMPANY_ATS_REVIEW_REQUIRED` remains. No browser is constructed, no source
    is enrolled and no browser work is queued by this decision.
- Tests added using synthetic loopback/fake sources only:
  - `tests/unit/test_mj_req_018_strategy_decision.py` covers ladder ordering,
    RSS alias, tier/order validation, documented-feed proof truthfulness,
    structured-first bypass of explicit/configured browser, browser fallback
    selection only when structured candidates are absent, fail-closed malformed
    configuration, loopback origin matching, ties, ignored non-automatic
    strategies, purity and JSON serialization without raw input echo.
  - `tests/integration/test_mj_req_018_structured_first_browser_decision.py`
    exercises ordinary `discover_company_source` using a synthetic loopback
    (`http://127.0.0.1:8765`) fake client and fail-closed browser construction
    guards: an RSS structured endpoint and a documented JSON Feed both bypass a
    configured same-origin browser fallback; an advertised dead feed with no
    structured result selects `COMPANY_BROWSER_FALLBACK_REQUIRED` when the
    exact loopback origin is configured and fails closed with
    `COMPANY_ATS_REVIEW_REQUIRED` when it is not.

## Held boundaries preserved

- No changes were made to #57 recovery paths, #71 `endpoints.py` /
  employer-endpoint paths, #78 `ats_migration.py` / migration paths, or held
  shared discovery files `services/company_discovery/monitoring.py`,
  `services/company_discovery/sources.py`,
  `services/discovery/sources/collect.py` or
  `services/discovery/sources/http_client.py`.
- No real-site or provider request, network socket, browser/Playwright launch,
  OCR runtime/install, crawler expansion, scheduler expansion, container,
  PostgreSQL/Redis fixture, application submission, settings change, paid
  feature, protection change, scan, push, PR metadata/ready/merge/queue action
  or GitHub job was started.

## Commands executed on `7e3bdd08cd159d99e2c7b165f752f8235a334ca7`

Interpreter: `H:\DEV\Orca\workspaces\MJobs\dsh-0430-19-finish\.venv\Scripts\python.exe`
(prepared by the pinned handoff script; isolated Python 3.12.10, `pip check`
reported `No broken requirements found.`).

```text
H:/DEV/MJobs-campaign/handoffs/prepare-worker-python.ps1
  -Worktree H:/DEV/Orca/workspaces/MJobs/dsh-0430-19-finish
  -ExpectedHead 7e3bdd08cd159d99e2c7b165f752f8235a334ca7
```

Result: PASS (isolated lock-matched workspace interpreter returned).

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  tests/integration/test_mj_req_018_structured_first_browser_decision.py
  tests/unit/test_documented_feed_admission_018.py
  tests/unit/test_company_job_endpoints.py
  tests/unit/test_company_source_choice_019.py
  tests/unit/test_source_adapter_contract_223.py
  tests/unit/test_source_adapter_contract_sustain_223.py
  tests/unit/test_source_strategy_admission.py
  tests/unit/test_company_source_capabilities.py
  tests/integration/test_mj_req_018_strategy_precedence.py
  tests/integration/test_mj_req_018_unverified_feed_precedence.py
  tests/integration/test_mj_req_018_documented_feed_provider_strategy.py
  tests/integration/test_mj_req_018_monitoring_feed_provenance.py
  tests/integration/test_public_company_discovery.py
  tests/integration/test_company_discovery.py
  tests/integration/test_company_career_candidates.py
  tests/integration/test_company_atom_destinations.py
  tests/integration/test_company_feed_xml_safety.py
  tests/integration/test_company_feed_quality.py
  tests/unit/test_company_ats_provider_contracts.py
  --tb=short
```

Result: **378 passed, 184 subtests passed** in 124.13s, zero failed/skipped.

```text
-m pytest -q -p no:cacheprovider
  tests/unit/test_mj_req_018_strategy_decision.py
  tests/integration/test_mj_req_018_structured_first_browser_decision.py
  --tb=short
```

Result: **51 passed** in 2.58s, zero failed/skipped.

```text
-m pytest -q -p no:cacheprovider
  tests/integration/test_mj_req_070_endpoint_documentation_readback.py
  tests/integration/test_mj_req_070_unicode_endpoint_readback_71.py
  tests/integration/test_mj_req_070_feed_provenance_lifetime_71.py
  tests/integration/test_monitored_source_strategy_fallback_297.py
  tests/integration/test_monitored_source_replacement_297.py
  tests/integration/test_company_source_view.py
  --tb=short
```

Result: **46 passed, 4 skipped** (PostgreSQL-gated cases require
`MJOBS_TEST_POSTGRES_URL`; not counted as passed), 2 subtests passed in 38.35s.

Also passed on `7e3bdd08cd159d99e2c7b165f752f8235a334ca7`:

- `python -m tools.verification.commit_provenance --commit HEAD`: PASS
  (provenance complete for 4 source files).
- `python -m tools.verification.catalogue`: PASS.
- `python -m tools.verification.progress validate`: PASS.
- `python -m tools.verification.progress_dashboard --check`: CURRENT.
- `python -m tools.ci.check_repository`: Public repository policy PASS
  (0 errors).
- `python -m tools.ownership_index --check`: Ownership index current.
- `git diff --check`: PASS.
- Resource gate observed before tests: FreePhysGiB 23.02 (>= 8),
  CommitPct 61.2 (<= 90).

## NOT_RUN / remaining gates

- NOT_RUN: hosted `CI / required`, independent non-author exact-head review of
  this new commit, pinned Docker Gitleaks scan or authorized CI secret scan
  (no separate scan grant), push / draft or ready PR publication, merge queue,
  deployment and external submission. Item 176 audit admission currently
  blocks publication/GitHub jobs and no publication authority was granted.
- NOT_RUN: full repository suite, PostgreSQL/Redis/Docker integration,
  real Chromium/browser execution, live provider/network checks, live endpoint
  documentation breadth and any OCR runtime/fallback tests. Issue #132 OCR
  remains environment-blocked (no local OCR backend installed; installation
  and external OCR services are prohibited).
- This slice implements the documented structured-endpoint versus browser
  fallback decision and production discovery routing only; it does not
  auto-enroll or schedule a browser source and does not prove bounded browser
  collection admission, live browser rendering, or canonical acceptance.
- MJ-REQ-018 / issue #19 remains OPEN/PARTIAL; use Refs #19 only, no Closes
  claim, no canonical acceptance matrix, PR queue or dashboard promotion.
- Publication, fresh secret scan, independent review, hosted checks and owner
  acceptance reconciliation remain with the coordinator/Lead;
  `planning/agent_handoffs/task_2ff86bd0520e.json` records the exact-head
  handoff.
