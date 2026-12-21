# MJ-REQ-297 autonomy verification

## Local implementation

The agent registry applies a host-declared registration policy: every
`ToolCapability` is classified exactly once as an allowed read scope, an
allowed side-effect scope, or prohibited. Only `LOCAL_JOB_TRACKING_WRITE` and
`MOCK_FIXTURE_ACTION` can be declared for registered side effects;
`APPLICATION_READ`, unclassified declarations, and prohibited declarations fail
registration before schema exposure. A new enum value without an explicit
policy classification fails closed at import time. Allowed local writes still
require the deterministic policy and human review gates.

This is a registration policy over host-authored declarations, not a sandbox
that verifies arbitrary handler behavior. The implementation and its tests do
not claim to control manual operations outside the registered tool boundary.

Tests cover the complete enum partition, each allowed side-effect scope, a
side-effect tool declaring only `APPLICATION_READ`, prohibited renamed tools,
rejected schema exposure, and existing deterministic refusal boundaries.

## Exact source and validation

The capability implementation commit is `8ef4fa9c1e0a6a0fb70ed5986f15dbc77c334a27`. The exact PR candidate
on which the listed test commands were executed was `67fc8282d448d0a51870b9ec915ca1884f34255e`; it includes
latest `origin/main` `06d85745231007e36db9ad919a894a7090ffc37e`. GitHub now reports PR #1833 base ref
`06d85745231007e36db9ad919a894a7090ffc37e`. This verification-record-only follow-up does not change executable
or test files. Commands ran from the assigned worktree with the pinned Windows
project interpreter.

Five-file targeted suite:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest tests/unit/test_agent_prohibited_capabilities.py tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_agent_tools.py tests/integration/test_agent_review_decisions.py tests/integration/test_agent_diagnostic_reruns.py -q
```

Result: **48 passed, 77 subtests passed**.

Broader ten-selector suite:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest tests/unit/test_agent_prohibited_capabilities.py tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_agent_tools.py tests/integration/test_agent_review_decisions.py tests/integration/test_agent_diagnostic_reruns.py tests/integration/test_live_submission_intent_admission.py tests/unit/test_host_safety.py tests/unit/test_dev_fixture_guard.py tests/integration/test_sensitive_answer_policy.py::SensitiveAnswerPolicyIntegrationTests::test_configured_demographic_text_stays_out_of_answer_bank_and_requires_review_for_export tests/integration/test_ai_task_settings_api.py::AITaskSettingsApiTests::test_all_disabled_keeps_deterministic_matching_and_factual_documents_available -q
```

Result: **128 passed, 114 subtests passed**.

Policy suite:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest tests/unit/test_sensitive_answer_policy.py -q
```

Result: **8 passed, 20 subtests passed**.

The compact index was regenerated from the acceptance matrices. Catalogue,
`progress validate`, dashboard `--check`, source commit provenance, and
`git diff --check` all PASS on this updated source/evidence tree; the dashboard
reports CURRENT. Hosted `CI / required` and the fresh exact-head independent
review remain separate pending gates.

## Runtime observation

Live runtime refusal and audit observation: **NOT_RUN**. This observation is not evidence for the local registration-policy result.
No live employer, real application submission, host mutation, hosted agent, or
deployed runtime was used.

Manual operations outside the registered MJobs agent-tool boundary cannot be
controlled by this application. Within that boundary, a side effect must use
one of the explicit side-effect capabilities, pass deterministic policy, and
receive human review before execution.
