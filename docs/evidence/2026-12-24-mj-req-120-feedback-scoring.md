# MJ-REQ-120: reviewed feedback preferences in match and saved-search scoring

Date: 2026-12-24 UTC. Base: `c5bf45f221422129391decd976b843bbe36d02b1`. Initial scoring commit: `7401d153cd48ee1ec9b7b8d84ee12141b595a9ba`. Follow-up blocker and freshness fix commit: `48c40be66300cd185589c6df3ed61ab3f596ee55`. Reconciliation breakdown commit: `ab5f96221893b5f55bb52157bc8205988d29ad32`.

## Scope

This slice connects explicitly reviewed feedback preferences (`MATCH_PREFERENCE_APPLIED` audit events) to deterministic scoring, not only advisory application priority. `services/matching/feedback_scoring.py` provides the shared evidence and validation rules.

- Deterministic factors for `salary`, `location`, `technology`, `seniority`, `company` and `overall`, with explicit evidence and `UNKNOWN` handling; latest decision per dimension wins by UTC `created_at` then stable event id; direction emphasis is weight 15 for `INCREASE` and 5 for `DECREASE` (base 10, step 5). Missing/unsupported evidence contributes no points and never becomes a negative qualification claim.
- `company` binds only to the exact stored reviewed `company_id`; `overall` binds only to the exact reviewed `job_id`; `seniority` binds only to the allowlisted normalized level snapshotted from `TOO_SENIOR` feedback.
- Wired into the MJ-REQ-112/113 component engine (`score_job_match`, `batch_score_job_matches`), saved-search/profile composition (`compose_selected_search_match`, `compose_profile_scoring`), persisted ordinary and selected-search recalculation, collection refreshes (`services/dedupe/source_values.py` `_refresh_match` used by `collect_source` default `refresh_matches=True` and worker source discovery), manual-capture and fixture-pipeline writers, draft previews, AI selected-search candidate scoring, explanation reads, saved breakdowns, job comparison and saved-search capture context.
- One shared `score_ordinary_match` path now persists current-method ordinary explanations with a reproducible `feedback_preference_score` receipt for every ordinary writer (recalculate, collection refresh, manual capture, fixture pipeline). Manual-capture and pipeline no longer write legacy-scope receipts.
- Match-explanation reads now fail closed (`MATCH_EXPLANATION_STALE_CONTEXT`) when applied feedback preferences changed without rescoring, including stale legacy rows with no receipt (`bool(feedback_preferences)` validation condition).
- Job comparison validates current match evidence and feedback freshness, maps stale cases to `JOB_COMPARISON_STALE_CONTEXT`, and preserves deduction and receipt validation.
- `preparation_priority.admission_snapshot` and the prepare admission route use the feedback-aware ordinary score; the aggregator bootstrap discovery threshold (`collect.py:606`) uses the same feedback-aware score.
- Saved-search captured-result contexts accept compatible pre-feature contexts without `feedback_preferences_sha256` only while no feedback preferences are applied; the new digest invalidates snapshots when a preference is applied.
- `apps/web/src/match-feedback.tsx` copy now states that a reviewed preference changes advisory application priority and deterministic match scoring after explicit apply, tells the user future scoring and application priority will explain the effect, and labels the applied list as scoring and priority preferences; `apps/web/src/match-feedback.test.tsx` covers the updated copy. No layout/CSS change was made.
- `apps/api/matching_explanations.py` and `apps/api/job_comparison.py` now project a reconciled breakdown in `scoring_contributions`. For ordinary matches, `_breakdown_contributions` promotes each `feedback_preference_score` adjustment (signed `delta_points`) and each explicit preferred-skill denial (`-applied_points`) into signed contribution rows instead of showing only the pre-denial `score_before_preferred_denial` baseline. For legacy-default selected-search composition, the stored composition rows remain and explicit denial rows are appended. Known weighted contributions sum to the final saved score; match-explanation also retains the ordinary `feedback_preference_score` receipt and its existing `preferred_skill_deductions`/points fields. The matching-explanation and job-comparison clients accept bounded signed weighted contributions while still rejecting malformed or inconsistent UNKNOWN rows, and both UIs display the signed rows plus a `Contribution total` / saved-score reconciliation line.
- New integration coverage in `tests/integration/test_feedback_preference_scoring.py::...::test_legacy_default_explanations_and_compare_reconcile_feedback_and_denial` uses a legacy-default saved search, an applied `BAD_SALARY` `INCREASE` preference, and an explicitly approved Kubernetes denial. It asserts ordinary score `55.37` is explained as `66.67` baseline + `-8.30` feedback + `-3.0` denial, the selected-search legacy-default path yields `54.97` with its composed rows plus `-3.0` denial, and `/jobs/compare` exposes the same reconciled target rows. Focused web tests cover signed-row client normalization and rendered reconciliation in both panels.

## Verification on exact code/test source `48c40be66300cd185589c6df3ed61ab3f596ee55`

Commands executed in this worktree with synthetic SQLite fixtures and offline npm cache:

```text
python -m pytest -q tests/unit/test_feedback_scoring.py tests/integration/test_feedback_preference_scoring.py tests/integration/test_feedback_preference_collection_refresh.py tests/unit/test_user_match_feedback.py tests/unit/test_application_priority.py tests/unit/test_application_priority_467.py tests/unit/test_selected_search_scoring.py tests/unit/test_profile_scoring.py tests/unit/test_preference_scoring.py tests/unit/test_match_components.py tests/unit/test_job_matching_engine.py tests/integration/test_matching_explanations_api.py tests/integration/test_matching_explanation_contributions.py tests/integration/test_match_explanation_consistency.py tests/integration/test_matching_explanation_stale_context_recovery.py tests/integration/test_saved_search_match_snapshots.py tests/integration/test_job_comparison_api.py tests/integration/test_job_comparison_api_recovery.py tests/integration/test_match_feedback_api.py tests/integration/test_selected_search_recalculation.py tests/integration/test_selected_search_ai.py tests/integration/test_explainable_matching.py tests/integration/test_preference_weighting.py tests/integration/test_manual_capture_matching_113.py tests/integration/test_spine.py tests/integration/test_job_matching_engine_integration.py tests/integration/test_preparation_priority.py tests/integration/test_source_value_resolution.py tests/integration/test_source_value_integrity.py tests/integration/test_aggregator_bootstrap_collection.py tests/integration/test_company_feed_quality.py tests/integration/test_prefilter_discover_worker.py
```

Result: **419 passed, 19 skipped (PostgreSQL-only subclasses), 182 subtests passed**. Source/worker/collection suites: `tests/integration/test_greenhouse.py tests/integration/test_remoteok.py tests/integration/test_preferred_company_discovery.py tests/integration/test_aggregator_company_identity.py tests/integration/test_aggregator_bootstrap_worker.py tests/integration/test_prefilter_discover_worker.py` -> **150 passed, 17 skipped, 418 subtests passed**.

New regression coverage (27 tests): `tests/unit/test_feedback_scoring.py` (14), `tests/integration/test_feedback_preference_scoring.py` (9, including legacy context compatibility, legacy-default explanations, preparation admission snapshot, job comparison freshness and manual-capture receipt), and `tests/integration/test_feedback_preference_collection_refresh.py` (4, including the exact 86.96 collection-refresh reproduction, legacy stale-row fail-closed recovery, worker source discovery refresh and prepare admission snapshot). The collection-refresh test asserts a default `collect_source(... refresh_matches=True)` refresh keeps `86.96` and its receipt instead of reverting to `100.0`, fails closed after a new preference until the next refresh, then deterministically incorporates both preferences (`88.46`). The worker test executes a real `DISCOVER` operation with a provider-HTTP mock around real `collect_source` and asserts `refresh_matches is True`, no primary `recalculate` call, and the preserved feedback receipt/score.

Web verification:

```text
npm ci --prefix apps/web --offline --ignore-scripts --no-audit --no-fund
npm --prefix apps/web exec vitest run src/match-feedback.test.tsx src/match-feedback-client.test.ts
npm --prefix apps/web run build
```

Result: **15 Vitest tests passed** and `tsc --noEmit` plus Vite production build passed (bundle-size advisory only). Browser/Playwright screenshots were **NOT_RUN**: this task prohibits starting anything that could open a GUI/browser window, and the local Python runtime also lacks the Playwright implementation modules. The copy change is therefore verified by rendered component assertions and the production build rather than screenshots.

Repository validators: `python -m tools.verification.catalogue` PASS, `python -m tools.verification.progress validate` PASS, `python -m tools.verification.progress_dashboard --check` CURRENT, `python -m tools.ci.check_repository` PASS (0 errors), `python -m tools.ownership_index --check` current, `python -m tools.verification.commit_provenance --commit HEAD` PASS, `git diff --check` PASS.

## Reconciliation verification on exact code/test source `ab5f96221893b5f55bb52157bc8205988d29ad32`

```text
python -m pytest -q tests/unit/test_feedback_scoring.py tests/integration/test_feedback_preference_scoring.py tests/integration/test_feedback_preference_collection_refresh.py tests/unit/test_user_match_feedback.py tests/unit/test_application_priority.py tests/unit/test_application_priority_467.py tests/unit/test_selected_search_scoring.py tests/unit/test_profile_scoring.py tests/unit/test_preference_scoring.py tests/unit/test_match_components.py tests/unit/test_job_matching_engine.py tests/integration/test_matching_explanations_api.py tests/integration/test_matching_explanation_contributions.py tests/integration/test_match_explanation_consistency.py tests/integration/test_matching_explanation_stale_context_recovery.py tests/integration/test_saved_search_match_snapshots.py tests/integration/test_job_comparison_api.py tests/integration/test_job_comparison_api_recovery.py tests/integration/test_match_feedback_api.py tests/integration/test_selected_search_recalculation.py tests/integration/test_selected_search_ai.py tests/integration/test_explainable_matching.py tests/integration/test_preference_weighting.py tests/integration/test_manual_capture_matching_113.py tests/integration/test_spine.py tests/integration/test_job_matching_engine_integration.py tests/integration/test_preparation_priority.py tests/integration/test_source_value_resolution.py tests/integration/test_source_value_integrity.py tests/integration/test_aggregator_bootstrap_collection.py tests/integration/test_company_feed_quality.py tests/integration/test_prefilter_discover_worker.py tests/unit/test_job_comparison.py tests/unit/test_matching_explainable_breakdown.py
```

Result: **449 passed, 19 skipped (PostgreSQL-only subclasses), 197 subtests passed**.

Focused web verification:

```text
npm --prefix apps/web exec vitest run src/matching-explanation-client.test.ts src/matching-explanation.test.tsx src/matching-explanation-workflow.test.tsx src/job-comparison-client.test.ts src/job-comparison-workspace.test.tsx src/job-comparison-workspace-recovery.test.tsx src/match-feedback.test.tsx src/match-feedback-client.test.ts
npm --prefix apps/web run build
```

Result: **92 Vitest tests passed across 8 files**; `tsc --noEmit` and Vite production build passed (bundle-size advisory only). The new signed-row tests are in `matching-explanation-client.test.ts`, `matching-explanation.test.tsx`, `job-comparison-client.test.ts`, and `job-comparison-workspace.test.tsx`; the legacy-default integration test adds score-changing feedback plus preferred-skill denial assertions for explanation, selected-search recalculation, and `/jobs/compare`.

Validators on `ab5f96221893b5f55bb52157bc8205988d29ad32`: `python -m py_compile` PASS; catalogue PASS; progress validate PASS; progress dashboard CURRENT; `check_repository` PASS (0 errors); ownership index current; `commit_provenance --commit ab5f962...` PASS (11 source files); `git diff --check` PASS.

## Safety and NOT_RUN

- Applying a reviewed preference remains an audit-only decision; stored matches do not change until the profile or selected search is explicitly scored or refreshed. Hard filters, saved-search membership, profile version/preferences, applications and worker operations remain unchanged by preference application.
- No external network/provider calls, external submissions, filesystem access outside this worktree, `C:\Tools\Diagnostics` access, local gitleaks binary, browser/GUI launch, Docker fixture or issue/PR closure action was performed. `npm ci` installed from the existing offline cache only.
- NOT_RUN: full `tests/unit` suite (long-running, not used for an acceptance claim; a partial prior run showed only pre-existing missing local Playwright module failures), PostgreSQL saved-search/comparison subclasses, browser Playwright workflows/screenshots (no-GUI rule and absent local Playwright implementation modules), live provider/connected acceptance, hosted CI and independent review.

## Remaining gap

MJ-REQ-120 remains **PARTIAL**. Live/provider and connected acceptance remains NOT_RUN, browser screenshots for the copy update remain NOT_RUN under the no-GUI rule, and canonical acceptance matrices were not modified by this worker. Coordinator-owned acceptance reconciliation is still required. Refs issue #121; no `Closes`/`Fixes` claim.
