# Wave-2 company discovery verification

2026-12-20 UTC. Issues #55 / MJ-REQ-054, #56 / MJ-REQ-055, #61 / MJ-REQ-060.
Branch: MulattoTech/finish-company-discovery.
Validated base: f549d11ead44d776f398216338aafb71fb03d3b7.

## Delivered behavior

Repeated observations now preserve the strongest official-domain evidence method.
Previously later verified observations could downgrade the recorded method, while
stronger candidate observations failed to upgrade it. Ranking now follows the
documented order even when methods have equal confidence. Existing verified-to-
candidate no-op behavior, locks, owner identity and evidence merging remain intact.

The regression exercises all 49 ordered pairs of the seven documented tiers,
checks confidence/verification/evidence/first-seen preservation, then reopens the
database and checks every persisted method. ExitStack disposes both engines before
TemporaryDirectory exits, including on assertion failure. The earlier Windows
cleanup failure is resolved; the focused suite passed twice consecutively.

## Executed verification

Windows, Python 3.12, SQLite; synthetic fixtures and controlled HTTP transports.
These checks ran against final executable source, unchanged throughout the runs.
Only this documentation was subsequently updated.

1. `python -m pytest -q tests/integration/test_domain_evidence_lock.py tests/unit/test_employer_domain_precedence.py`
   Twice: **9 passed, 129 subtests passed**, 1.97s and 1.72s.
2. `python -m pytest -q -rs tests/unit/test_employer_domain_precedence.py tests/integration/test_domain_evidence_lock.py tests/integration/test_company_discovery_trigger_matrix_054.py tests/integration/test_company_discovery.py tests/integration/test_official_domain_acquisition.py tests/integration/test_aggregator_bootstrap_worker.py tests/integration/test_public_company_discovery.py`
   **128 passed, 16 skipped, 176 subtests passed**, 88.04s. Skips require the
   disposable PostgreSQL subclass for actual lock-order races.
3. `python -m pytest -q tests/unit/test_official_domain_acquisition.py tests/unit/test_official_domain_preflight.py tests/unit/test_official_domain_review.py tests/unit/test_official_domain_sameas.py tests/integration/test_company_discovery_origin_review_55.py tests/integration/test_company_discovery_policy.py tests/integration/test_official_domain_sameas.py`
   **58 passed, 32 skipped, 120 subtests passed**, 20.79s. Skips are the policy
   PostgreSQL subclass because MJOBS_TEST_POSTGRES_URL is not configured.
4. `python -m tools.verification.catalogue`: PASS.
5. `python -m tools.verification.progress validate`: PASS.
6. `python -m tools.verification.progress_dashboard --check`: CURRENT.
7. `python -m compileall -q services/company_discovery/domains.py tests/integration/test_domain_evidence_lock.py`: PASS.
8. `git diff --check`: PASS.

## Issue acceptance and remaining gaps

| Issue | Locally demonstrated | Remaining scope |
| --- | --- | --- |
| #55 | Useful-job triggers, durable requests, corroborated enrollment, review/disablement/cancellation controls | Unverified origins without supported native/bootstrap proof remain NEEDS_ORIGIN_REVIEW; arbitrary employer-name-only intake is not automatic verified acquisition |
| #56 | Aggregator Job A produces employer-only B/C, matched API jobs survive reopen; native/feed refresh recurs through scheduler; replay is idempotent | Automatic chain remains bounded to supported proof and collection paths; unsupported ATS enumeration is explicit |
| #61 | Seven-tier ordering, intermediary exclusion, ambiguity, persisted reconciliation, candidate isolation, 49 reobservation combinations | Automatic native job-link acquisition is Greenhouse-specific; exhaustive acquisition across evidence producers is not claimed |

These are product scope limits, not live-network test blockers. Precise boundaries:
requests.record_discovery_request retains NEEDS_ORIGIN_REVIEW without supported
proof; domain_acquisition.native_job_link accepts Greenhouse; ats_enrollment
returns COMPANY_ATS_ENUMERATION_UNSUPPORTED outside Greenhouse/Lever.
This focused PR does not claim closure of #55/#56/#61 or change canonical acceptance.
Coordinator/auditor may assess whether separately approved 1.0 scope accepts
existing bounded paths; this worker does not infer that waiver.

## Unrun and publication boundaries

Live employer/provider/search network evidence: NOT_RUN, not a 1.0 blocker under
the assignment. PostgreSQL/RQ, browser, full repository suite: NOT_RUN.
Web build/type checks: not applicable to Python-only change.
Independent exact-head audit and hosted CI remain pending at publication.
Commit provenance is checked after committing and recorded in the PR/handoff.
Shared matrices, implementation state and PR queue remain coordinator-owned.
No secrets, rulesets, settings, workflows, submissions or main-branch writes.
Rollback is the focused source/test commit; no migration or data deletion needed.

