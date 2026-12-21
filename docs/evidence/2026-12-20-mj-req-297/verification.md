# MJ-REQ-297 autonomy verification

## Local implementation

The agent registry now classifies every `ToolCapability` exactly once as an
allowed read scope, an allowed side-effect scope, or prohibited. Only
`LOCAL_JOB_TRACKING_WRITE` and `MOCK_FIXTURE_ACTION` can authorize a registered
side effect; `APPLICATION_READ`, unclassified declarations, and all prohibited
capabilities fail registration before schema exposure. A new enum value without
an explicit policy classification fails closed at import time. Allowed local
writes still require the deterministic policy and human review gates.

Tests cover the complete enum partition, each allowed side-effect scope, a
side-effect tool declaring only `APPLICATION_READ`, prohibited renamed tools,
rejected schema exposure, and existing deterministic refusal boundaries.

## Exact source and validation

The validated source commit is `8ef4fa9c1e0a6a0fb70ed5986f15dbc77c334a27`. This branch includes the latest
`origin/main` commit `e39331a111b43dd5dcf5d53ba44c9c5d1a62364e`; GitHub still reports PR #1833 base ref
`290a762863717e2f4707d427ce052d8245cb7648`. Commands below ran from the
assigned worktree with the pinned Windows project interpreter.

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

Live runtime refusal and audit observation: **NOT_RUN**. This is not a 1.0
blocker under the current DoD. No live employer, real application submission,
host mutation, hosted agent, or deployed runtime was used.

Manual operations outside the registered MJobs agent-tool boundary cannot be
controlled by this application. Within that boundary, a side effect must use
one of the explicit side-effect capabilities, pass deterministic policy, and
receive human review before execution.
