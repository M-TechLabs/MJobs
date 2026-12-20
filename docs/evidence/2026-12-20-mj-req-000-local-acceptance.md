# MJ-REQ-000 local acceptance evidence — 2026-12-20

## Decision

**Local acceptance PASS; live-only observations remain NOT_RUN.** Under the
updated Finish Line 1.0 DoD, live provider credentials, authentication/session
recovery, and seven-dimension observations on live ATS instances are not 1.0
blockers. Real employer submissions remain OFF.

## Tested source

- PR: #1834
- Source head: `1eafc1b81b5916df34588514ba0e329854e007fa`
- Baseline main merged into the feature branch: `a6c7565ee5ee8a88a8f8bbfda19833aa0a08f637`
- Environment: pinned project venv, Python 3.12.10 on Windows

## Local contract coverage

- Every registered application adapter is exercised for route recognition and
  normalization, value-free form analysis, challenge/credential/custom-field
  handling, and explicit upload/submission capability boundaries.
- The shared mock workflow exercises approved-fact grounding and rejects
  unsupported or unapproved claims; policy tests cover match/quality gates,
  limits, duplicates/company windows, and sensitive questions.
- Multi-page state, supported synthetic validation, challenge refusal,
  confirmation, and manual session recovery are covered by local state and
  fixture tests. Unsupported provider actions remain explicitly unavailable;
  external submission remains disabled.
- These deterministic contracts are the local 1.0 acceptance boundary. The
  remaining provider-by-dimension observations require live provider access
  and are recorded separately in coordinator-owned `verification.md`.

## Executed validation

```powershell
& H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest -q -rs `
  tests/unit/test_mj_req_000_application_grounding.py `
  tests/unit/test_application_adapter_contract_matrix_225.py `
  tests/unit/test_application_state_contract.py `
  tests/unit/test_live_application_policy_sustain_231.py `
  tests/unit/test_application_preflight_dynamic_metadata.py `
  tests/unit/test_application_rehearsal.py `
  tests/unit/test_application_rehearsal_controls_fleet_t16_b.py `
  tests/unit/test_multipage_application_state.py `
  tests/unit/test_manual_auth_recovery.py `
  tests/unit/test_manual_auth_path_security.py `
  tests/unit/test_application_priority.py `
  tests/unit/test_application_priority_467.py `
  tests/unit/test_matching_application_priority.py `
  tests/unit/test_sensitive_answer_policy.py `
  tests/unit/test_document_validation.py `
  tests/unit/test_company_submission_window_152.py `
  tests/unit/test_submission_limit_configuration.py `
  tests/unit/test_application_attempt_state_contract_sustain_221.py `
  tests/unit/test_application_rule_gate_149.py `
  tests/unit/test_application_rule_engine_149.py `
  tests/unit/test_application_state_machine_137.py `
  tests/unit/test_application_confirmation_refusal_144.py `
  tests/unit/test_application_confirmation_indicators.py `
  tests/unit/test_source_description_collection_policy.py
```

Result: **413 passed, 1 skipped, 759 subtests passed** in 33.73 seconds.
The single skip is `tests/unit/test_manual_auth_path_security.py:179`, a
POSIX directory-mode admission case skipped on Windows; it is not counted as a
pass. Repository catalogue, progress validation, commit provenance, and
`git diff --check` also passed for the tested branch state.

## Live-only verification not performed

- Live ATS/provider authentication and browser-session recovery.
- Seven-dimension observations against live provider instances.
- Real external application submissions (OFF).

