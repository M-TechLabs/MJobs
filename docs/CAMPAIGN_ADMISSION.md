# Campaign dependency admission operator guide

This guide describes the local campaign admission implementation at source head
`6d7ca5a1b87a3b5b1bae181a1352cdcc97550cbe` (tree
`6271488a7bd327bc2bc41f8e0f3fb29f664195c7`). It is an operator reference, not an
approval to dispatch work, create a Task, release a hold, contact a provider, or
publish a change. Real Orca mutations still require a separately authorized run
and exact current readback.

## Source pins

| Component | Source commit | Scope |
| --- | --- | --- |
| Controller | `036cacdcd8bf28f8a7c62fecad73ded524ab5132` | Selector, durable claims, callbacks and remediation orchestration |
| Orca adapter | `157aa25a9fee4b38e34ba27e89ed5c08fc47634d` | Fixed-argv process boundary and exact Task readback |
| SQLite store | `3c9983503c44cb7762dc6e018190eb07d12461a1` | Durable single-claim and create/recovery journal |
| Retained report journal | `c6081a229b5db19495260d3a1225629f2790c78f` | Exact settled failure and blocker report binding |
| Runtime/worktree bound | `9f068f2231fedb1677dadc84a33ca815387aa402` | Configured runtime, retained evidence and bounded registered-worktree index |
| Joined source and runtime tests | `6d7ca5a1b87a3b5b1bae181a1352cdcc97550cbe` | Exact composed tree and later runtime hardening |
| Operator guide input | `ac8205700ddf747730da7863ff819de704817d57` | Earlier guide text; this revision realigns it to the joined source above |

The component commits are preserved source references; they are not a claim that
the current protected main already contains them. The local assembly candidate
must be qualified as a joined tree.

## Configuration and local state

The runtime reads its fixed user configuration and SQLite ledger through
`tools.verification.dependency_admission_runtime`. Configuration is strict JSON:
duplicate keys, unknown fields, unsupported imports/commands, and uncontained
paths fail closed. Keep configuration, ledger, report bytes, and workspace paths
outside version control. The status command opens an existing ledger read-only;
it does not create or migrate a missing ledger.

Configuration pins the exact project/run/campaign, coordinator, registered
tasks, contracts, verifier identities, evidence sources, remediation plans,
placement and gate policy. `execution_class` may be omitted. Only the exact
`ordinary_local` value is treated as ordinary local; it can clear the configured
operator/native holds only when both configured values are false. Unknown or
other classes retain those holds. It cannot clear policy or host holds, make
active inventory safe, authorize a Task placement, or substitute for exact task,
dispatch, evidence and verifier readback. This runtime does not define a separate
owner-hold field.

## Commands and event flow

Read status without invoking the selector or changing the ledger:

```powershell
python -m tools.verification.project_ready_queue --admission-status
```

The command reports bounded, redacted status. It requires its approved status
inputs alone and exits blocked when the read-only store or projection cannot be
validated. Do not interpret a missing ledger as an empty campaign.

`--admission-reconcile` requests one explicit fresh selector pass. It can reach
durable admission and launch logic under the supplied local configuration; it
is not a status or dry-run command. Use it only under a separately authorized
campaign run.

For completion-driven progress, use the native supervised callback with all four
exact identities:

```powershell
python -m tools.verification.project_ready_queue --admission-worker-done `
  --run-id <run_id> --task-id <task_id> --dispatch-id <dispatch_id> --message-id <message_id>
```

Orca's native supervised `worker_done` delivery wakes its coordinator. The
coordinator may invoke this callback only after explicit operator opt-in for the
preconfigured managed run and only from that exact delivered event, copying the
four identities directly from the event. This is a single event callback, not an
inbox poll or periodic worker; an initial catch-up, when separately authorized,
uses `--admission-reconcile`. Orca supports other event triggers, but the
installed trigger list has no `worker_done`; the installed agent hooks report
agent status and do not bind this callback. The checked-in `mjobs-delivery`
instructions and isolated event-to-CLI test document the manual coordinator
step, but do not activate or guarantee automatic invocation by Orca.

The runtime authenticates the exact run, registered task or approved verifier,
dispatch, and message before loading and running the selector-bound pass. A
verifier wake is accepted only for the exact configured verifier with a
successful result; a worker failure is handled only under the registered worker
failure rules. Callback text is not evidence and does not grant launch
authority. An unauthenticated wake returns `BLOCKED_ADMISSION_WAKE` with
dispatch not started.

## Task creation and recovery

Remediation plans are explicit trusted configuration. The runtime requires an
unmet exact prerequisite, a clear source gate, matching plan/scope fingerprints,
and an exact fresh Task inventory before taking a durable create claim. The
SQLite registration journal grants one create claim. It binds a Task only after
the fixed-argv adapter returns a registered Task whose run, exact marker, title,
status, and specification digest pass exact readback.

After an ambiguous create result, the runtime performs a separate exact-run
readback. A positive exact match may recover and bind the existing Task. A
complete inventory with the marker absent remains `UNKNOWN`/held: absence cannot
prove that the first external create had no effect, so it never authorizes a
second create. Incomplete, conflicting, or unscoped readback also remains held.
Only authenticated proof that the create had no effect can authorize retry under
the durable claim rules. Never edit the ledger to clear a hold.

## Evidence and boundaries

Worker reports and blocker messages are untrusted input. A blocker report is
accepted only after the exact worker failure and exact task, run, campaign,
contract, campaign fingerprint, and dispatch identities are bound. It describes
a claim; it does not satisfy a dependency. A configured independent verifier
must return a receipt bound to the expected producer, dispatch, actor, run,
contract, pin, digest, and source before evidence can satisfy a dependency.

`ordinary_local` is a configuration classification, not broad host authority.
Active or malformed host inventory, explicit policy holds, unavailable exact
readback, and unresolved identity keep admission held. A #403-specific hold is
not established by these sources. The #80 fixture records V42 native approval as
`NOT_GRANTED` and PostgreSQL evidence as `NOT_RUN`; this guide and its tests do
not authorize either run, external submissions, production changes, or a live
Orca Task creation.

## Issue #80 historical fixture and checks

The historical capsule fixture and first-party lifecycle test are Git-backed at
the retained source tree `a77ba0ad4072ed1039e379e14bb25309b38aea30` (tree
`a66537e077cacc6d0eee6b825b7c84f1b776e3fd`). The fixture binds PR #1618 head
`98510dff48f1c07c03c41859d5abb71165e1d2ca`, V42 `98aff317c95db9bda8016735159b03e3ac2a637c`,
and retained helper `222eed92a5be9c1e1e5a9241a3d19bd34926d46e`. The test checks
the capsule through an isolated Git worktree and uses a recording fake Orca
executable for the external boundary. It does not create a live Task.

Run from the exact candidate Git worktree, with those authentic Git objects
available:

```powershell
python -m pytest -q -p no:cacheprovider tests/integration/test_dependency_admission_capsule_binding.py
python -m pytest -q -p no:cacheprovider tests/unit/test_dependency_admission.py tests/unit/test_dependency_admission_controller.py tests/unit/test_dependency_admission_orca.py tests/unit/test_dependency_admission_runtime.py tests/unit/test_dependency_admission_status.py tests/unit/test_dependency_admission_store.py tests/unit/test_orca_blocker_report.py tests/unit/test_project_ready_queue.py
```

The focused negative control for an ambiguous create followed by exact marker
absence is:

```powershell
python -m pytest -q -p no:cacheprovider tests/unit/test_dependency_admission_runtime.py::test_unknown_create_with_exact_absent_readback_holds_without_resend
```

These commands qualify only the local source and stubbed external boundary. They
do not establish native V42, PostgreSQL, hosted CI, production, provider, or
whole-product acceptance.
