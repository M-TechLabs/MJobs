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
| `1` | readiness probe completed and at least one required check is not `PASS`, or an execution mode failed |
| `2` | `NOT_RUN` evidence, refused admission/usage, or an unavailable local dependency |
| `3` | `status` observed a non-terminal operation when its bounded wait ended; re-run the same command for the same id |
| `130` | interrupted (maintenance client only) |

`2` is the fail-closed result: it is what an agent must treat as "no admissible
evidence", never as success.

## `verification` document

```json
{
  "schema_version": 1,
  "document": "verification",
  "mode": "READINESS",
  "status": "PASS",
  "exit_code": 0,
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
  `schema_version: 1` report whose `functional` body is a version-2 report.
* `execution_mode` is `CONNECTED` or `DRY_RUN`.
* `external_submission_enabled` is always `false`.
* `scope`, `invocation_id`, a full 40-hex `revision`, and a full 64-hex
  `source_sha256` are present.
* every check row has a stable `status` from the fixed vocabulary and a
  non-empty `reason`.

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

`status` additionally validates the operation id and the `--max-wait`/`--timeout`
relationship before any request, accepts only loopback origins, reads at most
64 KiB under one absolute deadline, and is profile-scoped on the server. A
foreign, unknown or malformed id returns the identical 404 body, so the read
cannot be used to probe which operations exist.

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
