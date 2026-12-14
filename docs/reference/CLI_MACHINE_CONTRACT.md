# Agent-facing CLI machine contract (MJ-REF-040)

**Implementation:** `cli/contract.py`
**Shipped schema:** [`CLI_MACHINE_CONTRACT.schema.json`](CLI_MACHINE_CONTRACT.schema.json)
**Requirements:** MJ-REF-040 (#416), overlapping MJ-REQ-205 and MJ-REQ-207
**Exit-code authority:** `cli/contract.py` constants; enforced by `tests/unit/test_cli_contract.py`

This note defines the bounded machine-readable surface that Codex and other
authorized agents drive instead of scraping human-oriented text. It covers one
command family — the local verification CLI — plus the stable error codes of the
existing read-only maintenance client. It does not define, widen, or claim
deployment, browser, provider, hosted, or submission policy.

## Commands in scope

| Command | Modes | Mutates server state | Resumable |
| --- | --- | --- | --- |
| `python -m cli.verify_readiness --json` | observed readiness | no | no |
| `python -m cli.verify_readiness --connected --fixture --json` | isolated synthetic | no (owned fixture only) | no |
| `python -m cli.verify_readiness --dry-run --fixture --json` | isolated synthetic, zero submissions | no (owned fixture only) | no |
| `python -m cli.verify_readiness --full --fixture --json` | observed + isolated synthetic | no (owned fixture only) | no |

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

None of these commands is resumable, and each document states `resumable: false`.
They are read-only probes: they create no partial state, no work item, and no
operation to resume. Resumable semantics belong to the durable operation commands
(`cli.operation_progress`, worker operations) and are not asserted here.

## Fail-closed gates

Admission is decided before any network probe or child process: origin shape,
mode exclusivity, fixture admission, timeout bounds, and the execution-mode/flag
pairing are all validated first. A refused command performs no I/O and returns
`2`. Timeout and origin bounds are the same guards already used by the runtime
probe, so an agent cannot trade them for a longer wait.

## Verification

`python -m pytest -q tests/unit/test_cli_contract.py` covers the shipped-schema
drift check, document acceptance and rejection, registry completeness, the
readiness envelope, the structured refusal of every admission class, refusal
before any probe, and execution-report invariant validation. The pre-existing
CLI suites (`test_cli_verify_readiness.py`, `test_cli_verification_modes.py`,
`test_cli_main.py`) remain the behavior baseline and are not modified.
