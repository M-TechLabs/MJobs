# MJ-REQ-297 autonomy verification

## Local implementation

The agent registry now requires every side-effect tool to declare a frozen set
of host-owned capabilities. It rejects prohibited capability declarations
independently of tool names, including renamed host mutations, credential or
career-fact fabrication, demographic invention, CAPTCHA/MFA/access-control
bypass, anti-bot evasion, external application submission, unrelated-data
destruction, and unscoped manual operator actions. Exact prohibited names remain
rejected as a second guard. Allowed local job tracking and mock fixture actions
retain the existing deterministic policy and human-review gate.

Tests verify that denied registration exposes no model schema, an unscoped side
effect is rejected, prohibited aliases are rejected, and allowed reads and
reviewed fixture operations continue to work. The wider boundary suite verifies
durable denials for fabricated profile access, barriers, missing external
consent, operator rejection, and absent host operations.

## Validation

Run from the assigned worktree with the pinned project interpreter on source
head `e31c465bbd45636c414c1e0561974d24d942d575` (base `074e923bc0614d5209026dfb816bc8b8e54b15e5`).

The five-file targeted command was:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest tests/unit/test_agent_prohibited_capabilities.py tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_agent_tools.py tests/integration/test_agent_review_decisions.py tests/integration/test_agent_diagnostic_reruns.py -q
```

Result: **44 passed, 69 subtests passed** in 12.65 seconds.

The broader command also included live submission intent, host and fixture
safety, sensitive-answer, and AI task-setting selectors:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest tests/unit/test_agent_prohibited_capabilities.py tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_agent_tools.py tests/integration/test_agent_review_decisions.py tests/integration/test_agent_diagnostic_reruns.py tests/integration/test_live_submission_intent_admission.py tests/unit/test_host_safety.py tests/unit/test_dev_fixture_guard.py tests/integration/test_sensitive_answer_policy.py::SensitiveAnswerPolicyIntegrationTests::test_configured_demographic_text_stays_out_of_answer_bank_and_requires_review_for_export tests/integration/test_ai_task_settings_api.py::AITaskSettingsApiTests::test_all_disabled_keeps_deterministic_matching_and_factual_documents_available -q
```

Result: **106 passed, 91 subtests passed** in 19.36 seconds.

On the same source head, catalogue validation, progress validation, dashboard
check, source commit provenance, and `git diff --check origin/main...HEAD` all
passed. The follow-up acceptance-record corrections are documentation and
planning only; the current source behavior is unchanged.

## Runtime observation

Live runtime refusal and audit observation: **NOT_RUN**. This is not a 1.0
blocker under the current DoD. Local deterministic refusal and audit behavior
are covered by tests; no live employer, real application submission, host
mutation, hosted agent, or deployed runtime was used for this evidence.

Manual operations outside the registered MJobs agent-tool boundary cannot be
controlled by this application. Inside that boundary, side effects require an
explicit allowed capability, deterministic policy, and human review; prohibited
or unscoped actions fail registration before they can be offered to an agent.
