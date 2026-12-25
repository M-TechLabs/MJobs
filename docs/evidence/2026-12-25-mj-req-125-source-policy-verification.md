# MJ-REQ-125 / Issue #126 — Source-Specific Submission Policy Verification

- **Date:** 2026-12-25
- **Requirement:** `MJ-REQ-125` (Issue `#126`)
- **Branch:** `MulattoTech/g-126-policy`
- **Base commit (`origin/main`):** `19b27b0ebcbe0f9c0f86d6c459d70a450341ae09`
- **Status:** `PARTIAL` (external submission remains `OFF`; real ATS live submission, browser/E2E, PostgreSQL/Redis, full suites, gitleaks, and hosted CI were `NOT_RUN` locally)

## Open PR file-conflict check

Before editing, open PRs were listed with:

```text
gh pr list --state open --limit 100 --json number,title,headRefName,files,isDraft
```

20 open PRs were returned. Overlapping files held by open PRs were left untouched:
- `docs/spec/areas/application_automation.md` (PR `#2156`)
- `services/applications/submission_admission.py` (PR `#2148`)
- `apps/api/main.py` (PRs `#2019`, `#1969`, `#1947`)
- `services/applications/mock_adapter.py`, `tests/browser/test_controlled_dry_run_recovery.py`, `tests/integration/test_application_automation_mode_execution_124.py` (PR `#2019`)
- `packages/domain/profile.py`, `packages/persistence/store.py` (PR `#1969`)

## Gaps found and fixed (fail-closed)

1. **`services/automation/source_submission_policy.py` (`source_submission_policy_for_profile`):**
   - Previously returned permissive default `SourceSubmissionPolicy()` when `profile` was not a `Mapping` or when `profile["preferences"]` was a non-`Mapping` non-`None` value (`[]`, `""`, `False`, `0`, `"corrupt"`).
   - Now raises `ValueError("SOURCE_SUBMISSION_POLICY_INVALID")`, causing `resolve_source_submission_policy` to return `matched="INVALID_POLICY"`, `autofill=False`, `autosubmit=False`, `autosubmit_authorized=False`, and `reasons=["SOURCE_SUBMISSION_POLICY_INVALID"]`.
   - Missing or `None` `preferences` on a `Mapping` profile continues to return `SourceSubmissionPolicy()` defaults, matching existing `source_policy_gate.py`, `auto_submit_facts.py`, and unit tests.
2. **`apps/api/source_submission_policy.py` (`save_policy`):**
   - Previously unpacked `**(profile.get("preferences") or {})`, which raises `TypeError` (HTTP 500) on non-`Mapping` `preferences`.
   - Now raises HTTP `409` with `{"code": "SOURCE_SUBMISSION_POLICY_INVALID"}` before constructing the save payload.
3. **Tests added:**
   - `tests/unit/test_source_submission_policy_126.py`: `test_non_mapping_profile_or_preferences_fail_closed` and `test_non_boolean_external_submission_override_fails_closed`.
   - `tests/integration/test_source_submission_policy_api_126.py`: `test_corrupt_stored_preferences_fail_closed_on_read_and_save` (patches `store.profile` boundary due to known limitation below).

## Known limitations

- **`packages/persistence/store.py:481` (`Store._profile_on`):** Calling `store.profile(profile_id)` when `profile_versions.contact["preferences"]` in SQLite is a non-`Mapping` (`["corrupt"]`, `"corrupt"`) raises `AttributeError` on `data['preferences'].setdefault('form_preparation_enabled', True)` before reaching the API router. This was observed during the initial run of `test_corrupt_stored_preferences_fail_closed_on_read_and_save`. `packages/persistence/store.py` was not modified because open PR `#1969` holds it.
- Real external application submission stays **OFF** by default; no external submission was performed.

## Commands executed (post-edit, headless, one test file at a time)

| Command | Result |
| --- | --- |
| `python -m pytest -q tests/unit/test_source_submission_policy_126.py` | `9 passed, 39 subtests passed in 0.43s` (exit 0) |
| `python -m pytest -q tests/unit/test_source_policy_gate_126.py` | `6 passed, 17 subtests passed in 0.38s` (exit 0) |
| `python -m pytest -q tests/integration/test_source_submission_policy_api_126.py` | `6 passed, 8 subtests passed in 5.31s` (exit 0) |
| `python -m pytest -q tests/integration/test_source_policy_gate_consumers_126.py` | `14 passed, 10 subtests passed in 16.55s` (exit 0) |
| `python -m pytest -q tests/integration/test_auto_submit_rule_api_150.py` | `20 passed, 8 subtests passed in 20.52s` (exit 0) |

## Checks NOT_RUN locally

- Full `tests/unit`, `tests/integration`, `tests/browser`, `tests/e2e` suites: `NOT_RUN`
- PostgreSQL/Redis-backed integration tests: `NOT_RUN`
- Docker gitleaks scan (no local Docker run performed; relies on CI secret-scan job): `NOT_RUN`
- `npm --prefix apps/web run build` and `apps/web/src/source-submission-policy.test.tsx`: `NOT_RUN` (no `apps/web` edits)
- Hosted `CI / required` and independent non-author review: pending draft PR creation
