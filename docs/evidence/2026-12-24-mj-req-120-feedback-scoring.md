# MJ-REQ-120: reviewed feedback preferences in match and saved-search scoring

Date: 2026-12-24 UTC. Base: `c5bf45f221422129391decd976b843bbe36d02b1`. Code/tests commit: `7401d153cd48ee1ec9b7b8d84ee12141b595a9ba`.

## Scope

This slice connects explicitly reviewed feedback preferences (`MATCH_PREFERENCE_APPLIED` audit events) to deterministic scoring, not only advisory application priority. It adds `services/matching/feedback_scoring.py` as the shared evidence/validation rule and wires it into:

- the MJ-REQ-112/113 component engine and `score_job_match` / `batch_score_job_matches`;
- saved-search/profile scoring (`compose_selected_search_match`, `compose_profile_scoring`, `resolve_and_compose_profile_scoring`) used by persisted selected-search recalculation, draft previews, AI candidate snapshots, explanation reads and job comparison;
- persisted ordinary match recalculation (`recalculate`), manual-capture and fixture-pipeline match writers, with an exact reproducible `feedback_preference_score` receipt and saved-breakdown projection.

## Deterministic scoring rules

- Only the latest reviewed preference per dimension (UTC `created_at`, then stable event id) is used; input order never decides the winner.
- Direction is emphasis, matching advisory application priority: `INCREASE` weights the explicit factor at 15 and `DECREASE` at 5 (base 10, step 5). The factor is always explainable and never mutates profile preferences, scoring profile weights, saved-search criteria, hard eligibility or application state.
- `salary`: explicit annual USD profile preference vs complete employer/source annual USD posting range; overlap is 100, non-overlap is 0, missing/malformed remains `UNKNOWN`.
- `location`: explicit work-arrangement/remote-region fit evidence; any explicit mismatch is 0, positive match is 100, unsupported/missing remains `UNKNOWN`.
- `technology`: observed canonical job skills vs approved positive skill facts; overlap is 100, supported non-overlap is 0, absent/withheld/conflicting profile evidence remains `UNKNOWN`.
- `seniority`: only the exact normalized `experience_level` equal to the allowlisted level snapshotted from `TOO_SENIOR` feedback is scored (20); unmarked/different levels remain `UNKNOWN`.
- `company`: bound to the exact stored `company_id` from the reviewed feedback; `GOOD_MATCH` is 100 and `BAD_COMPANY` is 20 only for that employer; every other employer remains `UNKNOWN`.
- `overall`: bound to the exact reviewed `job_id`; `GOOD_MATCH` is 100 and `BAD_MATCH` is 20 only for that posting; other jobs remain `UNKNOWN`.
- `UNKNOWN` rows carry no raw/weighted score, stay out of the active denominator and never become a negative qualification claim. Negative-requirement hard gates remain final.

## Verification on exact tested source `7401d153cd48ee1ec9b7b8d84ee12141b595a9ba`

Commands executed in this worktree with synthetic SQLite fixtures:

```text
python -m pytest -q tests/unit/test_feedback_scoring.py tests/integration/test_feedback_preference_scoring.py tests/unit/test_user_match_feedback.py tests/unit/test_application_priority.py tests/unit/test_application_priority_467.py tests/unit/test_selected_search_scoring.py tests/unit/test_profile_scoring.py tests/unit/test_preference_scoring.py tests/unit/test_match_components.py tests/unit/test_job_matching_engine.py tests/integration/test_matching_explanations_api.py tests/integration/test_matching_explanation_contributions.py tests/integration/test_match_explanation_consistency.py tests/integration/test_matching_explanation_stale_context_recovery.py tests/integration/test_saved_search_match_snapshots.py tests/integration/test_job_comparison_api.py tests/integration/test_match_feedback_api.py tests/integration/test_selected_search_recalculation.py tests/integration/test_selected_search_ai.py tests/integration/test_explainable_matching.py tests/integration/test_preference_weighting.py tests/integration/test_manual_capture_matching_113.py tests/integration/test_spine.py tests/integration/test_job_matching_engine_integration.py
```

Result: **308 passed, 120 subtests passed**, zero skips. Additional focused consumers: `tests/integration/test_match_components_integration.py tests/integration/test_application_priority_api.py tests/integration/test_application_priority_467_api.py tests/integration/test_jobs_pagination_stability.py tests/integration/test_application_priority_app_mount.py tests/integration/test_matching_queue_priority_api.py` -> **31 passed, 33 subtests passed**. New slice tests: `tests/unit/test_feedback_scoring.py` (14 passed) and `tests/integration/test_feedback_preference_scoring.py` (8 passed), covering all six dimensions, unknown handling, latest-decision order independence, direction weights, hard-gate invariance, persisted selected-search rescoring, ordinary receipt/breakdown, explanation API current/stale behavior, legacy-default explanations, manual-capture legacy receipt and saved-search context digest invalidation.

Repository validators: `python -m tools.verification.catalogue` PASS, `python -m tools.verification.progress validate` PASS, `python -m tools.verification.progress_dashboard --check` CURRENT, `python -m tools.ci.check_repository` PASS (0 errors), `python -m tools.ownership_index --check` current, `python -m tools.verification.commit_provenance --commit HEAD` PASS (17 source files), `git diff --check` PASS.

## Safety and NOT_RUN

- Applying a reviewed preference remains an audit-only decision in the API/browser workflow; stored matches do not change until the profile or selected search is explicitly scored again. Hard filters, saved-search membership, profile version/preferences, applications and worker operations remain unchanged by preference application.
- No network/provider calls, external submissions, filesystem access outside this worktree, `C:\Tools\Diagnostics` access, local gitleaks binary, browser/GUI launch, Docker fixture or issue/PR closure action was performed.
- NOT_RUN: full `tests/unit` suite (long-running check was not used for an acceptance claim), PostgreSQL saved-search subclasses, browser Playwright workflows and web build (no `apps/web` change), live provider/connected acceptance, hosted CI and independent review. Existing UI copy in `apps/web/src/match-feedback.tsx` still frames the reviewed proposal as advisory-priority-only and was intentionally left unchanged in this backend slice; updating that copy needs the required UI screenshot/browser workflow.

## Remaining gap

MJ-REQ-120 remains **PARTIAL**. Live/provider and connected acceptance remains NOT_RUN, the existing UI proposal wording needs a reviewed copy/UI update, and canonical acceptance matrices were not modified by this worker. The capability matrix note that saved-search/job-match scoring remained incomplete is superseded by these focused offline results; coordinator-owned acceptance reconciliation is still required. Refs issue #121; no `Closes`/`Fixes` claim.
