# Local disposable Compose mock end-to-end smoke

`python -m tools.dev.compose_smoke --yes` runs the repository's hosted-CI
disposable Compose mock end-to-end check on local Docker. It reuses the same
`python -m cli.mock_e2e` entrypoint that
[`connected-acceptance.yml`](../../.github/workflows/connected-acceptance.yml)
runs in its **Disposable Compose / mock end-to-end** job, plus the existing
disposable fixture overlay and lifecycle guard in
[`tools/dev_fixture_guard.py`](../../tools/dev_fixture_guard.py).

## Usage

Run from the repository root with Python 3.12, project dependencies (the host
`cli.mock_e2e` imports `httpx`), and a reachable local Docker daemon with
Compose v2:

```powershell
python -m tools.dev.compose_smoke --yes
```

The runner prints the Compose project name, the loopback API port, the evidence
path, and the wall-clock runtime. On success it exits `0` and writes fictional
evidence JSON under `outputs/dev-compose-smoke/<project>.json` (ignored by
Git); override with `--evidence <path>`.

Options:

| Option | Meaning |
| --- | --- |
| `--yes` | **Required.** Confirms starting a disposable local Docker fixture; without it the command refuses before any subprocess. |
| `--project-name NAME` | Use an explicit project name. It must match `mjobs-fixture-<12 lowercase hex>`; otherwise refused. Default: freshly generated name. Inherited `COMPOSE_PROJECT_NAME` is ignored. |
| `--port PORT` | Use an explicit loopback API port (`1024-65535`). Reserved MJobs default/live ports `18700`, `18701`, and `18801` are refused. Default: a free ephemeral loopback port outside the reserved list. |
| `--evidence PATH` | Evidence JSON destination (default `outputs/dev-compose-smoke/<project>.json`; relative paths resolve from the repository root). |
| `--ttl-minutes N` | Disposable guard lease and watchdog TTL, `1-240` minutes (default `60`). |
| `--no-build` | Reuse the existing disposable image instead of building. Hosted CI builds, so the default builds. |

## What it runs

1. Validates the project allowlist and port, and requires `--yes`. It refuses
   `mjobs-micro`, `mjobs`, `mjobs-personal`, and every non-allowlisted project
   name before touching Docker. It never adopts an inherited
   `COMPOSE_PROJECT_NAME`.
2. Preflights `docker info` and `docker compose version`. If Docker is
   unavailable or the current user lacks permission, it refuses before
   starting any container.
3. Refuses to reuse an existing project with containers, volumes, or networks.
4. Builds/starts the same fixture profile as hosted CI using
   [`compose.yml`](../../compose.yml) and
   [`compose.dev-fixture.yml`](../../compose.dev-fixture.yml) with
   `MJOBS_OPERATION_MODE=FIXTURE`, `MJOBS_COMPOSE_MOCK=1`,
   `COMPOSE_PROFILES=fixture`, and `MJOBS_PORT=<free port>` on loopback. The
   disposable overlay supplies guard ownership labels, `restart: "no"`, and
   per-service CPU caps. The runner uses the dedicated local image tag
   `mjobs-local:dev-compose-smoke` rather than any live `mjobs-micro` image tag.
5. Runs `python -m cli.mock_e2e --api http://127.0.0.1:<port> --evidence
   <staging-path>` against the stack, then requires a freshly written bounded
   JSON evidence file reporting `PASS`, one matching fictional mock
   confirmation, two generated document manifests, safe identifiers, and
   external submission disabled. Missing, stale, oversized (size-checked before
   reading), malformed or contradictory evidence fails the smoke even when the
   entrypoint exited zero.
   The pre-restart evidence is staged beside the destination and published
   atomically to the requested path only after every restart check succeeds; a
   failed or interrupted run leaves no pre-restart `PASS` evidence at the
   destination and removes its staging file.
6. Restarts the disposable fixture's stateful services (`postgres`, `redis`,
   `mock`, `api`, `scheduler`, `worker`, `source-worker`,
   `company-discovery-worker`, `ai-worker`, `document-worker`). Before restart
   it records each service's container id, PID, state, health and start time;
   after restart it requires every one of those containers to be running and
   healthy with a changed runtime identity, so a stale pre-restart browser
   worker or mock observation cannot satisfy the restart proof. It then
   requires the restarted API's `/readiness` response to report `ready` with
   positive `configuration`, `database`, `schema`, `queue`, `worker`,
   `scheduler` and `mock` checks plus every required worker queue, and reads
   the persisted flow back through the public loopback API only: profile and
   canonical job count, `CONFIRMED` application with the same confirmation
   receipt, completed operation, persisted document identities/versions/digests,
   the duplicate `mock-run` request reusing the completed operation with
   submission count still one, and a read-only `confirmation-check` proving the
   restarted mock service still serves the persisted receipt. The verified
   result is recorded as `restart_readback` (including `service_runtime` and
   `readiness` check state) in the evidence JSON.
7. Verifies ownership labels and runs `docker compose ... --project-name
   <project> ... down --remove-orphans --volumes` for that one project in a
   `finally` block. Cleanup is skipped if ownership is ambiguous and reports
   `MANUAL_REVIEW_REQUIRED`; it never runs global `docker prune`, never removes
   unrelated volumes, and never targets the live project. Restart, evidence or
   readback failures still attempt the same cleanup and watchdog release.
8. Starts the existing guard watchdog for the TTL so an abandoned or
   hard-killed shell can be reaped later. Per-run `POSTGRES_PASSWORD` and
   `MJOBS_CREDENTIAL_ENCRYPTION_KEY` are generated into the subprocess
   environment only and are never written to `.env`, passed in command
   arguments, or printed; captured subprocess output is redacted. The per-run
   guard token is likewise generated for the disposable stack's environment,
   but the existing `tools.dev_fixture_guard watchdog` CLI requires it as a
   positional command argument
   (`python -m tools.dev_fixture_guard watchdog <project> <token> <expiry>`),
   so the local watchdog receives it in its argv only, not in its environment
   (the non-recovery watchdog inherits the ambient environment); the token is
   never written to `.env` or printed.

Exit codes: `0` pass; `1` run failure or Docker unavailable; `2` refused/usage
(including missing `--yes`, invalid project name, or reserved/invalid port);
`3` cleanup could not be proven (`MANUAL_REVIEW_REQUIRED`); `130` interrupted
(`KeyboardInterrupt` during the guarded run; cleanup is still attempted and a
cleanup failure reports `3`).

## Limitations

- This covers the hosted job's **mock end-to-end** step plus a bounded
  persisted mock-flow restart readback through the public API. It does not run
  the hosted browser/UI suites, the outage/interruption recovery proof
  (`cli.compose_recovery`), or fresh-project backup/restore
  (`cli.backup_acceptance`). Use the full hosted workflow or the existing
  guarded runbook for those checks.
- Docker Desktop/Linux engine and local build capacity are required. Building
  the image can take several minutes; `--no-build` reuses the dedicated local
  image if it already exists. If the daemon is unavailable or permission is
  denied, the check is **NOT_RUN** rather than passed.
- The stack is synthetic and loopback-only; external submission stays off and
  no live provider websites are contacted. Do not use this for persistent user
  data or real applications.
- The disposable overlay disables automatic container restarts (`restart:
  "no"`) and caps combined CPU usage. The smoke proves one explicit
  `docker compose restart` with fresh healthy runtime identities for the
  restarted services; it is not a crash/restart-policy or sustained
  outage-recovery proof. Follow
  [`EPHEMERAL_FIXTURES.md`](../runbooks/EPHEMERAL_FIXTURES.md) for those
  boundaries and for auditing or sweeping expired fixtures (`python -m
  tools.dev_fixture_guard audit` / `sweep --apply`).
- Relative `--evidence` paths resolve from the repository root. Custom paths
  outside the repository are the caller's responsibility to keep private.

## Tests

The safety rails are covered without Docker by mocked subprocess tests:

```powershell
python -m pytest -q tests/unit/test_dev_compose_smoke.py
```

The tests cover explicit `--yes`, live/non-allowlisted project refusal,
reserved port refusal, Docker-unavailable refusal, existing-project refusal,
cleanup on success and failure, ownership-mismatch fail-closed behavior,
allowlisted project/volume scoping, secret redaction, missing/stale/invalid
evidence refusal (including directory/symlink paths and an oversized file
before reading), the explicit restart command, restart/readback failure
cleanup, stale pre-restart browser-worker or mock observations and partial
restarts failing closed, interrupted runs not publishing pre-restart evidence,
restart readiness validation and restart readback acceptance/rejection against
a synthetic persisted mock flow. The local non-Docker restart proof
(`python -m pytest -q
tests/integration/test_mock_e2e_restart_readback_301.py`) stops the API/worker
and mock runtime, starts a fresh mock runtime on the same loopback origin that
can only serve the persisted receipt file, restarts a fresh API/worker stack on
the same SQLite database, and verifies the persisted browser profile sidecar
and public-API restart readback. When local Docker is unavailable, the actual
containerized smoke is reported as **NOT_RUN**; only the mocked safety-rail and
readback-contract tests pass.
