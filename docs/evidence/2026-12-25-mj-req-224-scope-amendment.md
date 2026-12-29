# MJ-REQ-224 scope amendment and verified 1.0 criterion

Issue #225 (MJ-REQ-224), owner decision 2026-12-25, recorded in the issue body
and in `docs/spec/areas/test_harness.md` section 224 while keeping
`docs/spec/source/MJobs_Startup_Prompt.original.md` lines 6038-6055 unchanged.
Branch `MulattoTech/amend-225`; tested `origin/main` revision
`a778dd1077e35ab55704ab46c00b0275acd2d5b3`.

## Amended criterion

For 1.0, review hand-off to the user is enough for nine adapters: BambooHR,
Dayforce, generic HTML, iCIMS, Jobvite, Oracle Taleo, SuccessFactors, Teamtailor
and Workday. Automatic filling (field fill, upload, validation, confirmation) is
deferred to after 1.0 and is not met for these nine; follow-ups are #2136-#2144.
The full seven-stage proof against controlled fixtures still applies to the
other seven adapters: Ashby, Breezy, Greenhouse, Lever, Recruitee,
SmartRecruiters and Workable.

The working requirement and the application area capability record were
amended in `docs/spec/areas/test_harness.md` and `services/applications/AREA.md`.
Canonical planning files (`planning/CAPABILITY_MATRIX.json`,
`planning/REQUIREMENT_INDEX.json`, `planning/REFERENCE_GAP_MATRIX.json`,
`planning/IMPLEMENTATION_STATE.json`, `planning/PR_QUEUE.json`,
`docs/PROGRESS_CARD.json`, `docs/PROGRESS_DASHBOARD.md`) were left unchanged
because open PRs #2084, #1966 and #1910 hold them. The canonical capability
matrix update therefore remains for the integration owner once those PRs land.

## Verified on `a778dd1077e35ab55704ab46c00b0275acd2d5b3`

Executed command (targeted headless/offline contract and controlled-flow files
only; no full suite):

```text
python -m pytest -q -p no:cacheprovider \
  tests/unit/test_application_adapter_contract.py \
  tests/unit/test_application_adapter_contract_matrix_225.py \
  tests/unit/test_application_adapter_contract_sustain_225.py \
  tests/unit/test_adapter_capability_225.py \
  tests/unit/test_application_adapter_fill_confirmation_225.py \
  tests/unit/test_application_adapter_inspection_failure_225.py \
  tests/unit/test_application_adapter_registry_parity_225.py \
  tests/unit/test_application_adapter_safety_225.py \
  tests/unit/test_dayforce_adapter_contract_361.py \
  tests/unit/test_jobvite_adapter_contract_358.py \
  tests/unit/test_taleo_adapter_contract_360.py \
  tests/unit/test_successfactors_adapter_contract_359.py \
  tests/unit/test_bamboohr_adapter_354_contract.py \
  tests/unit/test_generic_html_adapter_355_contract.py \
  tests/unit/test_icims_adapter_357.py \
  tests/unit/test_teamtailor_adapter_contract_352.py \
  tests/unit/test_workday_application_adapter.py \
  tests/integration/test_adapter_contract_gap_225.py \
  tests/integration/test_recruitee_controlled_fill_confirmation_225.py \
  tests/integration/test_smartrecruiters_controlled_flow_225.py \
  tests/integration/test_workable_controlled_flow_225.py \
  tests/integration/test_breezy_controlled_flow_225.py \
  tests/integration/test_greenhouse_controlled_flow_225.py \
  tests/integration/test_ashby_owned_dry_run_225.py \
  tests/integration/test_smartrecruiters_durable_review_225.py \
  tests/integration/test_confirmation_readback_225.py
```

Result: **364 passed, 642 subtests passed**, 0 failed, 0 errors, 0 skipped, in
116.42s. Browser flows launched headless Chromium only against local intercepted
or loopback fixtures; no external ATS or submission was used.

### Seven adapters with all seven stages

`test_application_adapter_contract_matrix_225.py`,
`test_application_adapter_registry_parity_225.py`,
`test_application_adapter_contract_sustain_225.py` and
`test_application_adapter_contract.py` cover ATS detection, route
normalization/navigation, value-free question handling, no public action
surfaces and validation for Ashby, Breezy, Greenhouse, Lever, Recruitee,
SmartRecruiters and Workable. Field fill, upload and confirmation are proved by
`test_application_adapter_fill_confirmation_225.py` (Ashby, Greenhouse, Lever
through `prepare_reviewed_fixture` and the mock-server receipt),
`test_ashby_owned_dry_run_225.py` (reviewed fill/upload dry run) and the headless
controlled-flow tests for Breezy, Recruitee, SmartRecruiters and Workable.
Greenhouse validation and upload are also exercised in real headless Chromium by
`test_greenhouse_controlled_flow_225.py`; synthetic validation covers all seven
in `test_synthetic_validation_stage_proves_contract_for_implemented_adapters`.

Greenhouse `/submit` confirmation note: `GreenhouseApplicationAdapter.
detect_mock_fixture_confirmation` accepts only the owned native path
`/ats/native/greenhouse/[AB]/submit`. That matches the mock server's native form
action and receipt URL (`fixtures/mock_server.py` lines 712-722 and 732-777),
`owned_ats_execution._forwarding` POST route (`path + "/submit"`) and
`validate_native_receipt` expected `confirmation_url`
(`origin + native["path"] + "/submit"`). The four adapter-only flow tests use
their own synthetic `/confirmation` fixtures, so the difference is test-fixture
layout rather than a Greenhouse confirmation gap. Receipt re-detection and
malformed/absent receipt handling also pass in
`test_application_adapter_fill_confirmation_225.py`.

### Nine adapters accepted on detection/review hand-off

`test_application_adapter_contract_matrix_225.py`,
`test_application_adapter_contract_sustain_225.py` and
`test_application_adapter_registry_parity_225.py` cover detection
(`generic_html` intentionally returns `NO_MATCH` and falls back to its generic
review adapter), route normalization, deterministic value-free analysis and
human-review gating for all sixteen adapters. Per-adapter contract suites
verify review-only capability flags and the absence of action surfaces for
BambooHR (`test_bamboohr_adapter_354_contract.py`), Dayforce
(`test_dayforce_adapter_contract_361.py`), generic HTML
(`test_generic_html_adapter_355_contract.py`), iCIMS
(`test_icims_adapter_357.py`), Jobvite (`test_jobvite_adapter_contract_358.py`),
Oracle Taleo (`test_taleo_adapter_contract_360.py`), SuccessFactors
(`test_successfactors_adapter_contract_359.py`), Teamtailor
(`test_teamtailor_adapter_contract_352.py`) and Workday
(`test_workday_application_adapter.py`, `test_adapter_capability_225.py`).
Automatic field fill, upload, validation and confirmation remain not met and
are recorded as deferred for these nine.

## Limits

No hosted CI, independent review, live ATS journey or full test suite was run;
those remain pending publication and review. The docs-only amendment itself was
not merged when this evidence was recorded.
