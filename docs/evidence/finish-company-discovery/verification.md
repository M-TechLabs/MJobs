# Company discovery 1.0 local acceptance

2026-12-20 UTC; #55 / MJ-REQ-054, #56 / MJ-REQ-055, #61 / MJ-REQ-060.
Branch: MulattoTech/finish-company-discovery.
Validated base: f549d11ead44d776f398216338aafb71fb03d3b7.

## Delivered behavior

Persisted domain observations retain the strongest documented evidence method,
including equal-confidence ties. Stronger candidate evidence upgrades the method;
weaker verified observations cannot downgrade it. Existing verified-to-candidate
no-op behavior, identity, locks and evidence retention remain intact. The 49-pair
regression proves all seven tiers in both orders and persistence after reopen.
ExitStack disposes both SQLite engines before temporary directory removal.

The new finish-line contract composes real aggregator intake, operation execution,
domain corroboration, employer enrollment, canonical imports, matching, API
readback, restart and scheduler refresh. Only external responses are controlled.
A pre-existing unrestricted saved search admits the automatically learned source:
no user adds that source to an allowlist after enrollment. Initial Job A exposes
employer-only B/C; after reopening the database, normal scheduling imports later
Job D. A second scheduling pass coalesces active work. Disabling the collector
prevents further scheduling. Application attempts remain zero.

## Acceptance mapping

| Requirement | Executed local proof | Disposition |
| --- | --- | --- |
| #55: attempt recruiting-infrastructure discovery for useful unmonitored employers | trigger-matrix automatic intake tests; aggregator bootstrap worker; native first-party acquisition; new finish-line restart contract | Local 1.0 PASS |
| #56: aggregator, employer identity/domain, career infrastructure/ATS, automatic source enrollment, current jobs, normal pipeline, continued monitoring | test_aggregator_trigger_immediately_imports_employer_only_jobs_through_api_after_reopen plus test_aggregator_flywheel_restarts_refreshes_and_respects_disable; public/native enrollment and scheduler tests | Local 1.0 PASS |
| #61: seven ordered evidence tiers and exclusion of intermediaries | EmployerDomainPrecedenceTests; persisted tier reconciliation/reopen tests; all 49 ordered persistence pairs; origin-review and acquisition negative controls | Local 1.0 PASS |

The earlier gap table conflated these requirements with universal ATS collection
and exhaustive acquisition from every possible evidence producer. The exact #61
text specifies preference order and intermediary exclusion; it does not require
a collector for every ATS. The exact #55 requires an attempt, not fabricated
success when origin proof is absent. NEEDS_ORIGIN_REVIEW is a preserved safe
outcome. Section 63 of the area spec separately owns provider detection breadth.

Supported automatic native-link acquisition is Greenhouse-specific; ATS enumeration
supports Greenhouse/Lever and bounded supported feeds/structured pages. Unsupported,
ambiguous, opted-out, disabled or uncorroborated paths retain existing explicit
review/refusal behavior. This is not a claim of universal provider compatibility.
No guard, consent setting or trust boundary was relaxed for acceptance.

## Verification

Windows/Python 3.12/SQLite, controlled HTTP responses, no live employer requests.

- `python -m pytest -q tests/integration/test_domain_evidence_lock.py tests/unit/test_employer_domain_precedence.py`:
  twice 9 passed, 129 subtests passed (previous source commit, unchanged here).
- `python -m pytest -q -rs tests/integration/test_company_discovery_finish_line.py tests/unit/test_employer_domain_precedence.py tests/integration/test_domain_evidence_lock.py tests/integration/test_company_discovery_trigger_matrix_054.py tests/integration/test_company_discovery.py tests/integration/test_official_domain_acquisition.py tests/integration/test_aggregator_bootstrap_worker.py tests/integration/test_public_company_discovery.py`:
  129 passed, 16 PostgreSQL-only skips, 176 subtests passed, 93.74s.
- After strengthening the new test to use a pre-existing unrestricted saved search,
  `python -m pytest -q tests/integration/test_company_discovery_finish_line.py`:
  1 passed, 4.41s. This is the only executable change after the broad run.
- Affected acquisition/origin/policy suite from the prior source commit, unchanged:
  58 passed, 32 PostgreSQL-only skips, 120 subtests passed.
- Catalogue, progress validation, dashboard, Python compilation: PASS.
- Diff check covers the complete PR and staged changes, including the documentation
  EOF whitespace responsible for the prior hosted policy-job failure.
- Commit provenance is run after commit; exact head recorded in PR/handoff.

## Remaining gates and live-only evidence

Live employer/provider/search-provider responses, real latency/rate behavior and
availability: NOT_RUN; not 1.0 blockers under the assigned DoD.
PostgreSQL lock-order subclasses: NOT_RUN (48 skipped across recorded suites);
these results establish SQLite behavior, not PostgreSQL concurrency.
RQ, browser and full repository suite: NOT_RUN. Web build/type checks are not
applicable to this Python/test change. No UI was changed.
Independent exact-head audit and CI / required remain mandatory pending gates.
Local acceptance is not merged acceptance, release authorization or a live claim.

Shared acceptance matrices, implementation state and PR queue remain coordinator-
owned. No secrets/settings/workflows/main changes or real application submissions.
Rollback is the focused commits; no migration or data deletion is required.
