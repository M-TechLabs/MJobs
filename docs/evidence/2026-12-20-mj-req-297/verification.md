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

Run from the assigned worktree with the pinned project interpreter:

```powershell
H:\DEV\MJobs\.venv\Scripts\python.exe -m pytest tests/unit/test_agent_prohibited_capabilities.py tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_agent_tools.py tests/integration/test_agent_review_decisions.py tests/integration/test_agent_diagnostic_reruns.py -q
```

Result on this source revision: 106 passed, 91 subtests passed in 26.87 seconds. The final PR head also contains documentation and planning acceptance updates.

## Runtime observation

Live runtime refusal and audit observation: **NOT_RUN**. This is not a 1.0
blocker under the current DoD. Local deterministic refusal and audit behavior
are covered by tests; no live employer, real application submission, host
mutation, hosted agent, or deployed runtime was used for this evidence.

Manual operations outside the registered MJobs agent-tool boundary cannot be
controlled by this application. Inside that boundary, side effects require an
explicit allowed capability, deterministic policy, and human review; prohibited
or unscoped actions fail registration before they can be offered to an agent.
