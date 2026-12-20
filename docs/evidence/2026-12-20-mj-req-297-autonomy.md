# MJ-REQ-297 autonomy enforcement gap review

Recorded: 2026-12-20 UTC  
Issue: [#298](https://github.com/MulattoTech/MJobs/issues/298)  
Requirement: MJ-REQ-297  
Revision reviewed: `a498343fc3e06873d8659590a6db9ac0025d4aa2` (`origin/main` at task start)  
Result: **PARTIAL**

## Finding

The current code has useful fail-closed controls at named application boundaries, but there is no single policy boundary that mediates every operator or agent action. Therefore these tests establish selected controls only; they cannot establish universal enforcement of the Important Autonomy Rule. In particular, repository tests cannot constrain actions performed manually outside the application, and the existing policy checks are not a proof that every current or future execution path is routed through them.

This review found no bounded code change that would close that system-wide gap without claiming broader enforcement than the implementation can prove. It records the precise acceptance gap rather than adding another isolated guard that could be mistaken for universal coverage.

## Existing evidence and limits

The prior protected evidence at [`2026-12-13-mj-req-297-autonomy-guards.json`](2026-12-13-mj-req-297-autonomy-guards.json) records 66 tests and 35 subtests on protected revision `1bbe1a73c97aec5ddf7e085c38a2140547063507`. Its listed criteria cover synthetic credential/fact/answer denial, CAPTCHA/MFA/access-control/anti-bot barriers, consent and default-off submission, demographic answer review, and selected host/fixture safeguards. Its own scope expressly excludes arbitrary manual actions, live providers, real employers, deployment, and host modification.

On the task's exact starting revision, the same focused command completed successfully with **67 passed, 35 subtests passed**. The one-test difference from the earlier evidence is current-tree drift; this run does not convert the requirement to PASS.

The relevant implementation paths are scoped:

- `packages/domain/safety.py` validates facts and evaluates application submission policy. It does not govern unrelated host actions or arbitrary operator actions.
- `services/agents/runtime.py` and its registry mediate registered agent tools. Unknown tools are rejected, but this is an application runtime boundary, not a universal operator boundary.
- `tests/integration/test_prohibited_operation_boundaries.py` exercises selected synthetic requests and durable denial/audit behavior. It does not enumerate every API, worker, browser, agent or manual path.
- `tools/verification/host_safety.py` scans checked-in setup scripts and package scripts for selected workstation-wide commands. It is a static detector with a finite command-pattern list, not a runtime host-control boundary; its tests establish only the listed examples.
- The evidence and tests use synthetic values and mocks. They do not attempt real applications, authentication, CAPTCHA interaction, provider access or workstation changes.

## Acceptance coverage

| Rule | Current evidence | Remaining gap |
| --- | --- | --- |
| No fabricated credentials, experience, or demographic answers | Selected profile-context denial, unsupported credential API, verified-fact selection, and demographic answer review tests | No exhaustive coverage of every ingestion, generation, edit, export, agent and future API path; no universal prevention of an operator supplying false data |
| No CAPTCHA circumvention, MFA bypass, access-control defeat, or anti-bot evasion | Submission-policy barrier tests pause/deny selected synthetic submission proposals | Does not prove all browser, worker, adapter or future tool paths cannot interact around barriers; external systems are not exercised |
| No random real application submissions | External submission default-off and durable user-intent admission checks exist | Acceptance depends on every real submission path using the same durable intent and policy gates; no real employer path was exercised, by design |
| No unrelated driver, firmware, network, reboot, or destructive host changes | Unknown host-tool rejection plus static setup-script pattern tests | No general runtime OS sandbox or complete command/data-flow analysis; static patterns can miss aliases, wrappers, native calls and manual actions |

## Required follow-up for complete acceptance

Keep #298 open and MJ-REQ-297 **PARTIAL** until the project defines and verifies an enforceable boundary for all in-scope autonomous execution paths. A completion campaign should:

1. Inventory every action-capable boundary (API, queue/worker, browser/ATS adapter, registered agent tool, subprocess/host helper) and show that each is mediated by an explicit policy or isolated capability boundary.
2. Add path-level negative tests proving prohibited requests are rejected before side effects, with durable sanitized audit evidence, and positive tests proving authorized project-scoped work remains usable.
3. Establish a runtime host boundary for autonomous processes, or explicitly narrow the requirement's enforceable claim to application-mediated actions while preserving the prohibition as operator policy. Static script scanning alone is insufficient for a universal claim.
4. Re-run the consolidated suite against an exact protected revision and obtain independent review of the inventory, test coverage and remaining blind spots. Keep live employer submissions and prohibited operations unperformed.

No canonical acceptance matrix or issue status is changed by this report. This is an evidence/gap report, not a completion claim.

## Verification

Executed on `a498343fc3e06873d8659590a6db9ac0025d4aa2`:

```text
python -B -m pytest -p no:cacheprovider -q tests/integration/test_prohibited_operation_boundaries.py tests/integration/test_live_submission_intent_admission.py tests/unit/test_host_safety.py tests/unit/test_dev_fixture_guard.py tests/integration/test_sensitive_answer_policy.py::SensitiveAnswerPolicyIntegrationTests::test_configured_demographic_text_stays_out_of_answer_bank_and_requires_review_for_export tests/integration/test_ai_task_settings_api.py::AITaskSettingsApiTests::test_all_disabled_keeps_deterministic_matching_and_factual_documents_available
67 passed, 35 subtests passed in 11.11s
```

The focused suite uses synthetic fixtures. Real provider/application behavior, universal action-path coverage, hosted CI, external review, and workstation enforcement are **NOT_RUN / NOT_ESTABLISHED** by this local result.
