# Agent-facing CLI machine contract (MJ-REF-040)

**Implementation:** `cli/contract.py`
**Shipped schema:** [`CLI_MACHINE_CONTRACT.schema.json`](CLI_MACHINE_CONTRACT.schema.json)
**Requirements:** MJ-REF-040 (#416), overlapping MJ-REQ-205 and MJ-REQ-207
**Exit-code authority:** `cli/contract.py` constants; enforced by `tests/unit/test_cli_contract.py`

This note defines the bounded machine-readable surface that Codex and other
authorized agents drive instead of scraping human-oriented text. It covers one
command family — the local verification CLI — the resumable single-operation
read, plus the stable error codes of the existing read-only maintenance client.
It does not define, widen, or claim deployment, browser, provider, hosted, or
submission policy.

## Commands in scope

| Command | Modes | Mutates server state | Resumable |
| --- | --- | --- | --- |
| `python -m cli.verify_readiness --json` | observed readiness | no | no |
| `python -m cli.verify_readiness --connected --fixture --json` | isolated synthetic | no (owned fixture only) | no |
| `python -m cli.verify_readiness --dry-run --fixture --json` | isolated synthetic, zero submissions | no (owned fixture only) | no |
| `python -m cli.verify_readiness --full --fixture --json` | observed + isolated synthetic | no (owned fixture only) | no |
| `python -m cli.operation_progress status --profile P --operation-id ID` | one profile-owned durable operation | no | yes (re-run to resume observation) |
| `python -m cli.operation_progress status … --wait` | same, polled until terminal or `--max-wait` | no | yes (bounded) |

Readiness is a single bounded `GET /readiness` observation. It reports only what
the local API explicitly returned; anything absent is `NOT_RUN`, never `PASS`.
The execution modes keep their existing reports and are not re-shaped here.

## One document per invocation

`--json` emits exactly one JSON document per invocation:

* a `verification` document on **stdout** for a completed readiness probe;
* an `error` document on **stderr** for a command refused before any probe or
  child process ran.

Both documents carry `schema_version` and a `document` discriminator, so a driver
parses one stream, checks `document`, and branches. No document carries response
bodies, request targets, provider identifiers, credentials, or other private
fields; refusal messages are canonical strings that never echo caller input.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | readiness probe completed and every required check is `PASS`, or an execution mode passed |
| `1` | confirmed blocking evidence only: at least one required check explicitly `FAIL`, or the service answered yet did not declare readiness; also an execution-mode failure |
| `2` | `NOT_RUN` evidence: the probe was absent, unreachable, malformed or incomplete; also refused admission/usage and an unavailable local dependency |
| `3` | `status` observed a non-terminal operation when its bounded wait ended; re-run the same command for the same id |
| `130` | interrupted (maintenance client only) |

`2` is the fail-closed result: it is what an agent must treat as "no admissible
evidence", never as success. `1` never means "we could not tell"; it is reserved
for evidence that positively confirms a blocker, so a caller can distinguish a
broken deployment from an unreachable one.

These 0/1/2 values are the **machine-readable `--json` document contract** and
parser refusals keep their existing `2`. Ordinary text output (no `--json`)
deliberately keeps its historical result-based `0`/`1` contract — ready or not
ready — so existing text-mode callers are not broken; a caller that needs the
confirmed-blocker versus absent-evidence distinction must read the JSON
document. The `evidence` field below is what carries that distinction.

## `verification` document

```json
{
  "schema_version": 1,
  "document": "verification",
  "mode": "READINESS",
  "status": "PASS",
  "exit_code": 0,
  "evidence": "READY",
  "resumable": false,
  "observed_at": "2026-12-14T05:34:10.915730+00:00",
  "api_origin": "http://127.0.0.1:18700",
  "scope": "observed API runtime readiness",
  "provenance": {
    "source": "live_api_runtime_probe",
    "read_only": true,
    "verified_facts_only": true
  },
  "checks": {"Configuration valid": "PASS", "PostgreSQL reachable": "PASS"}
}
```

`checks` values are the fixed vocabulary `PASS`, `FAIL`, `NOT_RUN`, `BLOCKED`.
`provenance` is constant and truthful: the document comes from a live, read-only
API probe whose check values are derived only from explicit observed facts. It is
not a deployment, functional, browser, or acceptance claim.

### Evidence and outcome

`evidence` states how much the probe actually observed, and it is derived
deterministically from the observed check values so a caller never has to infer
it from prose:

| `evidence` | `status` | exit | Rule |
| --- | --- | --- | --- |
| `READY` | `PASS` | `0` | the service answered `200` with `status: ready` and every required check is `PASS` |
| `CONFIRMED_NOT_READY` | `FAIL` | `1` | at least one required check is explicitly `FAIL`, or a validated body has every check `PASS` yet the service did not declare readiness (for example `status: degraded`) |
| `INCOMPLETE` | `NOT_RUN` | `2` | the service answered, some checks are `PASS`, and the rest are absent `NOT_RUN`, with no explicit `FAIL` |
| `UNAVAILABLE` | `NOT_RUN` | `2` | no usable probe evidence at all: transport failure, timeout, non-`200` (whose body is not validated), malformed body, or every required check absent |

A confirmed failure always wins over unavailable siblings, so a mixed response
with one explicit `FAIL` and several absent checks is `FAIL`/`1`. The reverse is
never done: absent evidence is never promoted to `FAIL`, and an unreachable API
is never reported as a confirmed broken one.

## `error` document

```json
{
  "schema_version": 1,
  "document": "error",
  "mode": "READINESS",
  "status": "ERROR",
  "exit_code": 2,
  "resumable": false,
  "error": {"code": "CLI_FIXTURE_REQUIRED", "message": "isolated execution requires explicit --fixture admission"}
}
```

`error.code` is drawn from the registry below and `error.message` is the
canonical string for that code, so a driver may key on the code alone.

## `operation` document

Emitted on **stdout** by `python -m cli.operation_progress status`, exactly once
per invocation, including when the operation is still running.

```json
{
  "schema_version": 1,
  "document": "operation",
  "mode": "STATUS",
  "profile_id": "profile-1",
  "api_origin": "http://127.0.0.1:18700",
  "observed_at": "2026-12-14T05:34:10.915730+00:00",
  "scope": "one profile-owned durable operation",
  "operation_id": "operation-1",
  "operation_type": "PREPARE",
  "entity_id": "profile-1",
  "state": "RUNNING",
  "terminal": false,
  "resumable": true,
  "current_step": "FINALIZING",
  "progress": 40,
  "retry_count": 1,
  "recovery_summary": "RETRY: NETWORK_ERROR",
  "error_category": "NETWORK_ERROR",
  "provenance": {
    "source": "live_operation_progress_probe",
    "read_only": true,
    "verified_facts_only": true
  }
}
```

`terminal` is true exactly for `COMPLETED`, `FAILED`, `BLOCKED`, `CANCELLED`,
`DEAD_LETTERED` and `DISCARDED`. `resumable` means the *observation* can be
resumed by re-running the same command for the same operation id; it is true
exactly while the operation is non-terminal. It never means the work will resume
or that a retry is authorized.

The document is built only from the API's fixed public allowlist. Raw `params`,
`error`, `recovery_metadata`, `lease_expires_at`, `attempt_count`, `resume_result`
and `manual_auth_owner` are never returned. **Retry and discard eligibility is
deliberately not reported**: it depends on kind- and status-specific rules that
are not a stable read contract, so those remain explicit, audited
`POST /operations/{operation_id}/retry|discard|cancel` actions. Reading status
never mutates server state.

## Error-code registry

Admission and usage gates (`cli.verify_readiness`) are machine-readable:

| Code | Meaning |
| --- | --- |
| `CLI_USAGE_INVALID` | the command line is not a valid invocation |
| `CLI_MODE_CONFLICT` | more than one of `--connected`, `--dry-run`, `--full` |
| `CLI_FIXTURE_REQUIRED` | an execution mode was requested without `--fixture` |
| `CLI_API_NOT_ALLOWED` | `--api` was supplied to an isolated execution mode |
| `CLI_FLAG_REQUIRES_EXECUTION_MODE` | `--fixture`/`--connected-timeout` without an execution mode |
| `CLI_TIMEOUT_INVALID` | `--timeout` is not finite and in `(0, 30]` |
| `CLI_CONNECTED_TIMEOUT_INVALID` | `--connected-timeout` is not in `[1, 120]` |
| `CLI_API_INVALID` | `--api` is not a credential-free HTTP(S) origin |

Durable operation reads use three codes:

| Code | Meaning |
| --- | --- |
| `CLI_OPERATION_NOT_FOUND` | unknown profile, unknown id, foreign id, or malformed id; one code so ownership is not disclosed |
| `CLI_OPERATION_PROGRESS_INVALID` | the response body was not one valid operation record |
| `CLI_OPERATION_PROGRESS_UNAVAILABLE` | transport failure, non-404 HTTP status, compressed body, or deadline exceeded |

`cli.__main__` remains a text-error surface for backward compatibility and its
codes are registered, not converted into envelopes:

| Code | Meaning |
| --- | --- |
| `CLI_ORIGIN_INVALID` | base URL is not a canonical numeric loopback origin |
| `CLI_REMOTE_UNAVAILABLE` | response was unavailable, redirected, or undecodable |
| `CLI_RESPONSE_INVALID` | response body was not a JSON object |
| `CLI_RESPONSE_TOO_LARGE` | response exceeded the bounded read limit |
| `CLI_HEALTH_INVALID` | liveness payload did not match the local-first contract |
| `CLI_SOURCES_INVALID` | sources payload was malformed or over the row limit |
| `CLI_UNSUPPORTED_COMMAND` | the selected subcommand is not implemented |

`cli.operation_progress` keeps its existing `{"error":"operation progress
unavailable"}` text and is intentionally out of this contract; changing it would
break protected assertions.

## Execution-report invariants

Modes that execute still emit their own reports; `contract.validate_execution_report`
pins the invariants an agent may rely on:

* `--connected`/`--dry-run` emit `schema_version: 2`; `--full` emits an outer
  `schema_version: 1` report whose `functional` body is a version-2 report with
  an exact integer `schema_version: 2`; a missing or different embedded
  `schema_version` (including `1`, `3`, `"2"`, booleans, or floats) is refused
  even when the outer `manifest` matches the mutated body.
* `execution_mode` is `CONNECTED` or `DRY_RUN`.
* `external_submission_enabled` is always `false`.
* `scope`, `invocation_id`, a full 40-hex `revision`, and a full 64-hex
  `source_sha256` are present.
* `checks` matches the exact fixed inventory for the declared `execution_mode`;
  every check row has a stable `status` from the fixed vocabulary and a
  non-empty, non-whitespace `reason`.
* when present, `cleanup` is an object with a stable `status` and a non-empty,
  non-whitespace `reason`; `NOT_RUN` cleanup is coherent only when every check
  is also `NOT_RUN`, and cannot accompany executed (`PASS`/`FAIL`/`BLOCKED`)
  checks.
* a report with any executed check (`PASS`/`FAIL`/`BLOCKED`) includes valid
  `cleanup` evidence; an all-`NOT_RUN` report without cleanup remains partial.
* a `FULL` report with `status: PASS` has `exit_code: 0`, every functional check
  `PASS`, and proven `cleanup` status `PASS`; `status: FAIL` never has
  `exit_code: 0`, `schema_version`/`exit_code` are exact integers (not booleans
  or floats), and `runtime_before`/`runtime_after`/`revision_identity` are
  objects.
* a `FULL` report with `status: FAIL` and `exit_code: 1` must have failing
  evidence: when both runtime snapshots are ready with identical deployment
  identity matching the `CONNECTED` functional revision, source/clean identity
  matches, cleanup is `PASS`, and no functional check is `FAIL`/`BLOCKED`, the
  evidence supports `PASS`/`0` or partial `2`, so the contradictory
  `FAIL`/`1` lifecycle status is refused with exit `1` in text and `--json`.
* a `FULL` report binds timezone-aware ordered timestamps
  `started_at <= runtime_before.observed_at <= functional.started_at <=
  functional.finished_at <= runtime_after.observed_at <= finished_at`; stale or
  reused earlier report/snapshot evidence is refused instead of claiming
  completion from a prior unrelated run.
* `runtime_before`/`runtime_after` snapshots carry boolean readiness with a
  non-empty typed check map and coherent deployment identity metadata: a
  present deployment requires the `Deployment identity` check to be `PASS`,
  missing deployment metadata permits only `NOT_RUN`/absent identity evidence
  and cannot claim readiness, complete deployment identity when present;
  `revision_identity` records status, clean-tree/matching-input booleans, and
  both source revisions/digests. `PASS` and partial (`NOT_RUN`, exit `2`)
  evidence requires both snapshots ready with identical deployment identity
  matching the `CONNECTED` functional revision and matching source/clean
  identity; mismatched inner/outer run evidence fails with exit `1`.
* emitted `FULL` reports carry a `manifest` SHA-256 digest binding the outer
  schema/mode/timing/status/exit fields and the `runtime_before`,
  `runtime_after`, `functional`, and `revision_identity` components; readback
  rejects a substituted older-but-individually-valid component whose digest no
  longer matches the enclosing report.
* reports reject unexpected fields in the outer report, runtime snapshots,
  revision identity, check rows, and cleanup, and reject malformed optional
  values (`observations`, `runtime`, `workspace`, runtime `scope`/`api_origin`);
  a valid partial report whose optional sections are simply absent (for example
  after restart) remains readable with exit `2` in text and `--json`, while
  corrupt, inconsistent, or extra malformed data returns a clear failure with
  exit `1` in both modes. Malformed outer `status` values of any JSON shape,
  including unhashable arrays or objects, are refused as a structured failure
  with exit `1` in text and `--json` instead of raising an uncaught crash.
* a partial runtime report may omit optional runtime fields, but any present
  `pid`/`parent_pid` is a positive exact integer, `python`/`platform`/
  `database`/`execution` are non-empty strings, `dependencies` is a string map,
  and unexpected runtime fields are refused as malformed evidence.
* execution reports and their completion evidence are representable as strict
  JSON without coercion: no non-JSON values, `NaN`/`Infinity`, non-string
  object keys, or tuple/set containers that `json.dumps` would coerce into a
  different shape. Optional dependency and lifecycle observations (for example
  `runtime.dependencies`, `observations`, and `cleanup`) are refused with exit
  `1` in both text and `--json` modes when they would be coerced; text reports
  the canonical failure reason and `--json` refuses to emit a coerced document
  with a bounded error instead of an unhandled serialization error.
* `--json` completion rendering falls back to compact strict JSON when
  pretty-printing deeply nested valid evidence exceeds the indentation
  recursion budget, so one strict JSON document is still emitted and text and
  `--json` exit codes agree for coherent partial, failed, and passed reports.
* the ordinary execution command validates its completion report against these
  invariants and refuses inconsistent or truncated encodings with exit `1`
  while preserving exit `2` for a valid partial (`NOT_RUN`) report. Missing
  runtime, source, or revision-identity evidence in FULL text readback renders
  as failure lines with exit `1` rather than crashing, keeping lost evidence
  distinct from an intentional valid partial report; text readback reports the
  canonical validation reason for the malformed shape.

## Resumption

Verification commands are read-only probes that create no partial state, so their
documents state `resumable: false`. `cli.operation_progress status` is the
resumable surface: the caller keeps the persisted `worker_operations.id` it
received when the operation was queued, and re-running the same command after a
client restart resumes observation of that same row without creating, retrying,
cancelling or otherwise mutating anything. A bounded `--wait` converts observed
completion into exit `0`/`1`, and expiry into exit `3`.

## Fail-closed gates

Admission is decided before any network probe or child process: origin shape,
mode exclusivity, fixture admission, timeout bounds, and the execution-mode/flag
pairing are all validated first. A refused command performs no I/O and returns
`2`. Timeout and origin bounds are the same guards already used by the runtime
probe, so an agent cannot trade them for a longer wait.

The readiness probe keeps its existing origin contract: `--api` accepts an
explicit credential-free `http`/`https` origin with no user info, query,
fragment or path, and `http://127.0.0.1:18700` is the documented default. It is
deliberately not restricted to loopback, so an explicit self-hosted origin still
works; `trust_env` proxying and redirects stay disabled and the body is capped at
64 KiB. `cli.operation_progress` is the stricter surface and accepts loopback
origins only.

`status` additionally validates the operation id and the `--max-wait`/`--timeout`
relationship before any request, accepts only loopback origins, reads at most
64 KiB under one absolute deadline, and is profile-scoped on the server. A
missing profile, a foreign id, an unknown id and a malformed id all return the
identical `404` body `{"detail":{"code":"OPERATION_NOT_FOUND"}}` from the detail
endpoint, so the read cannot be used to probe which profiles or operations
exist. The legacy list route keeps its own `OPERATION_PROFILE_NOT_FOUND` answer
for a missing profile; only the additive detail endpoint collapses the three
conditions, and it remains a read-only GET.

## Verification

`python -m pytest -q tests/unit/test_cli_contract.py` covers the shipped-schema
drift check, document acceptance and rejection, registry completeness, the
readiness envelope, the structured refusal of every admission class, refusal
before any probe, and execution-report invariant validation.

`tests/unit/test_cli_operation_status.py` covers the operation document and exit
mapping, redaction, bounded wait, versioned refusals, and two fresh CLI
subprocesses resuming one persisted SQLite operation without changing its row.
`tests/integration/test_operation_progress_detail_api.py` covers the additive
detail GET: profile scoping, the identical foreign/unknown/malformed 404, the
fixed allowlist, and an unchanged list contract. The pre-existing CLI suites
(`test_cli_verify_readiness.py`, `test_cli_verification_modes.py`,
`test_cli_main.py`, `test_cli_operation_progress.py`) remain the behavior
baseline and are not modified; `list`/`watch` output and error bytes are
untouched.

`tests/unit/test_cli_verify_readiness_outcomes.py` covers the evidence-to-status
mapping, including the mixed confirmed-`FAIL`-plus-unavailable case, and
`tests/unit/test_cli_verify_readiness_subprocess.py` binds readiness receipts to
real fresh-subprocess outcomes for ready, confirmed failure, incomplete and
unavailable, each with its own exact command, exit code, schema-validated
document and a content digest. Readiness receipts are kept separate from the
status-by-operation-id receipts and from mocked unit collection; no receipt is
treated as evidence for the other surface.

`tests/integration/test_operation_progress_detail_cli_mounted.py` closes the
whole end-to-end loop: it builds the application the way production builds it,
serves it on an owned loopback socket with uvicorn, and runs two fresh
`python -m cli.operation_progress status` processes against the **mounted**
detail route for the same persisted operation id. It proves resumption after a
client restart, an unchanged row (the route is a read), the equivalent
`OPERATION_NOT_FOUND` refusal for missing profile, foreign id and unknown id,
and the public allowlist. Operation receipts from this path are kept separate
from the readiness receipts and from mocked unit collection.
