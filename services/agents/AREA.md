# Local agent tool boundary

Owns the typed tool catalog, proposal-only side-effect gate, value-free
durable run traces, and least-data prompt projection for MJ-REF-013/014. It
does not own model/provider calls, browser sessions, database connections
exposed to a model, or external application submission.

## Public interfaces

- `ToolRegistry` registers server-owned JSON schemas and host-side handlers.
- `AgentRuntime` runs bounded tool-call batches with a host-bound profile/task
  context and records trace metadata in the existing append-only audit table.
- Page-reading handlers must declare `max_pages` for the run and call
  `AgentToolContext.consume_page()` immediately before each page fetch. The
  host checks the run deadline before granting a permit, grants no permit
  without an explicit limit, denies fetches after either budget is exhausted,
  and persists only the declared limit and consumed count. Direct in-process
  `AgentRuntime` calls enforce deadlines cooperatively; the product diagnostic
  entrypoint runs the complete read-only diagnostic in a child process and
  terminates that process at its total declared attempt budget, then persists
  a value-free `TIME_BUDGET_EXHAUSTED` terminal when a synchronous handler is
  still running.
- `POST /agents/diagnostics` accepts only bounded read-only slices and creates
  a fresh `AgentRuntime` in an isolated process. The server owns the registry,
  profile/task scope and per-attempt and total process deadlines. An optional
  page maximum is rechecked and persisted even when a handler is preempted.
  The route limits in-flight diagnostic workers to two; clients cannot submit
  handlers or reopen proposals through this route. Diagnostic agreement
  remains explicitly `NOT_ESTABLISHED` as correctness evidence.
- A review proposal or explicit `REVIEW_REQUIRED` outcome terminates dispatch
  immediately. No later queued tool call or diagnostic attempt runs until a
  separate authorized action; the exact-proposal review path remains available.
- `AgentRuntime.review` revalidates the exact proposal, requires a human review
  decision, applies the registered deterministic policy, then executes a
  side-effect handler at most once.
- `build_default_registry(store)` registers task-scoped verified-profile reads
  and a local job-disposition proposal. It exposes no provider or browser tool.
- `build_task_prompt(...)` creates bounded provider-neutral system/user messages;
  its default profile projection is empty and explicit requests use the existing
  task allowlist, approved-fact filter, denylist and value-free audit.

## Requirements and dependencies

- Requirements: MJ-REF-013 and MJ-REF-014; preserves MJ-REQ-000,
  MJ-REQ-008, MJ-REQ-121, MJ-REQ-140; reuses the task allowlist from
  `services/career_profile`.
- Persistence: append-only `audit_events`; no new table or migration.
- Tests: `python -m unittest tests.integration.test_agent_tools tests.integration.test_agent_task_prompts -v`.

## Security constraints

Tool schemas contain data contracts only. Do not pass a Store, SQL connection,
filesystem, socket/network client, process, or browser handle to a model. Keep
tool arguments strict and bounded, traces free of raw prompts/arguments/results,
and side effects behind a matching proposal ID, explicit user review, and a
deterministic policy. Submission remains disabled and access-control/CAPTCHA
evasion is prohibited.
