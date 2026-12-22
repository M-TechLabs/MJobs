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

### Local base refresh at 2026-12-22 20:55 UTC

Merged main `76d927eb3d792ecc97b15ebdc501daddd99067ba` into local
`31e6a10d8a07a747099efccb9da096873ad94489` without conflicts, producing
`2ba02c915234b839e47c1f3d49d053aff7db393f`. Incoming changes affect only
`tests/integration/test_source_http_socket_budget.py` and
`tests/unit/test_sqlite_shared_budget_admission.py`. Guard code, all services
and the previously tested guard/broader/policy selectors are unchanged.

The five-file command below plus `tests/unit/test_sensitive_answer_policy.py`
was executed together on the identical precommit merged tree: **56 passed,
97 subtests passed in 9.43s**. Earlier separate counts 48/77 and 8/20 remain
historical records; the broader 128/114 suite was not rerun in this light-only
refresh. Its unchanged source evidence remains recorded below. No heavy
local gates, incoming unrelated test suites or hosted checks were run.

Planning regeneration produced no content changes: dashboard CURRENT,
catalogue and progress PASS, original 283/50/33 and reference 38/11/10.
Merge provenance and diff checks PASS. This subsequent evidence, queue and
handoff update is documentation-only. Publication remains held; fresh
exact-head hosted CI and independent DeepSeek audit are required after push.

### Earlier full scoped revalidation

Revalidated on Windows on 2026-12-22 at approximately 20:24-20:27 UTC.
The tested merged source is `f5490df7621f45d1695748d7889a85510a11e813`,
combining PR head `26c91140c2e6d644def244035c4b1752b65bffe9` with verified
main `dba1378a4fd9e55f4306bb8b9ae6df8cf214d9b7`. The merge was conflict-free.
The guard implementation and focused guard tests are byte-identical to
`26c91140`; no capability classification or review gate was weakened.
The five-file suite ran on the identical precommit source tree; the broader
and policy suites were rerun on committed `f5490df76` with the interpreter below.
This evidence/queue/handoff follow-up changes no executable or test inputs.

Historical lineage: implementation `8ef4fa9c1e0a6a0fb70ed5986f15dbc77c334a27`
was included in tested candidate `67fc8282d448d0a51870b9ec915ca1884f34255e`
with then-base `06d85745231007e36db9ad919a894a7090ffc37e`.
The delta from `67fc8282` to `26c91140` changed only this evidence file and
text in CAPABILITY_MATRIX, IMPLEMENTATION_STATE and PR_QUEUE; it did not
change executable code or tests. Those revisions are historical, not the
current base or fresh acceptance evidence. Earlier 44/69 and 106/91 counts
were historical results superseded by the executed commands below.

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

`python tools/mjobs_reconcile_planning.py --apply` and
`python -m tools.verification.progress_dashboard --write` regenerated the
index, card and dashboard without promoting any acceptance state. Original
requirements: 283 PASS / 50 PARTIAL / 33 NOT_RUN. Reference items remain
separate: 38 PASS / 11 PARTIAL / 10 NOT_RUN. Combined index: 321 / 61 / 43.

Catalogue, `progress validate`, `reference_provenance`, source commit
provenance and `git diff --check` PASS; dashboard `--check` reports CURRENT.
The Linux-only `python -m tools.ci.secret_scan` cannot run on this Windows
host. The Windows Gitleaks 8.30.1 archive was verified against its release
checksum (SHA256 `d29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e`).
`gitleaks.exe git . --log-opts=origin/main..HEAD --redact --no-banner
--report-format json --report-path <temporary-redacted-report>
--gitleaks-ignore-path .gitleaksignore` passed with no leaks.

Publication is queued for the coordinator's hosted-budget admission; the
remote PR remains at `26c91140` until an admitted non-force push. Hosted
`CI / required` and fresh independent DeepSeek review are NOT_RUN for the
new head. Old green checks do not certify it. Auto-merge stays off and labels
are unchanged. Merge queue is active; no manual merge is authorized.

## Runtime observation

Live runtime refusal and audit observation: **NOT_RUN**. This observation is not evidence for the local registration-policy result.
No live employer, real application submission, host mutation, hosted agent, or
deployed runtime was used.

Manual operations outside the registered MJobs agent-tool boundary cannot be
controlled by this application. Within that boundary, a side effect must use
one of the explicit side-effect capabilities, pass deterministic policy, and
receive human review before execution.
