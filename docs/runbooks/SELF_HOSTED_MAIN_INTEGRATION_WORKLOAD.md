# Optional current-protected-main integration workload

This optional, manually dispatched workload runs a fixed slice of the current
protected `main` integration suite on the two-runner local fleet. It is
separate from the historical `cc318677` benchmark and does not change
`local-runner-benchmark.yml`, `local-runner-pilot.yml`, hosted pull-request
checks, fork checks, merge-group checks or the required CI gate. The workload
is for an approved backlog validation on protected `main`; it is not a PR,
fork or merge-queue runner.

## Workflow and trust boundary

The reviewed entry point is
`.github/workflows/local-runner-main-integration.yml` with `permissions: {}`.
It is triggered only by `workflow_dispatch` and is pinned by its SHA-256 in
`tools/ci/check_repository.py`; any edit requires fresh review and a
replacement pin.

Every job must satisfy all of these guards before the workload starts:

- `github.repository == 'M-TechLabs/MJobs'`, `github.ref == 'refs/heads/main'`,
  `github.event_name == 'workflow_dispatch'` and `github.run_attempt == 1`.
- `github.workflow_ref` is exactly
  `M-TechLabs/MJobs/.github/workflows/local-runner-main-integration.yml@refs/heads/main`.
- The required `expected_main_sha` input is exactly 40 lowercase hexadecimal
  characters and equals both `github.sha` and the pre-provisioned checkout's
  `HEAD`. The checkout must be clean and non-shallow. There is no branch, PR,
  ref or command input; callers cannot select a different revision or test
  command.
- The required `runner_label` is a fresh `mjobs-main-route-<32 lowercase hex>`
  label. `expected_runners` is exactly two distinct owned JIT runner names
  matching GitHub's runner-name alphabet. The actual `runner.name` must be in
  that pair. The workflow runs on
  `[self-hosted, linux, x64, mjobs-current-main-integration, <runner_label>]`.
- The runner is not root, has no Docker socket, receives no secrets, and
  executes the workload through an `env -i` Python process. The disposable
  PostgreSQL fixture must reject an incorrect password.

The fixed workload is integration shards `1` and `2` of `8` from the current
protected-main checkout, with `max-parallel: 2`, `fail-fast: false`, a
30-minute job timeout, `MJOBS_CI_POSTGRES_TEMPLATE=0`, and the hosted skip
contract (`python -m tools.ci.run_shard --suite integration --index <1|2>
--count 8 --hosted`). The shard indices and count are not caller inputs.

## Operator handoff and required coordination

This change does not modify the existing benchmark/pilot workflows or their
external operator scripts. Live use requires coordination with Zoomies and the
prior external pilot owner for a reviewed operator launcher/completion variant
that handles this workflow's different file, temporary group, labels, inputs
and source path. Until that variant is reviewed and approved, the existing
operator scripts remain the benchmark-only entry points and no live dispatch
is authorized.

The operator uses the same fenced two-attempt handoff:

1. Record the approved issue or validation request and exact protected-main
   SHA. Capture the owned controller's `HostConfig.RestartPolicy.Name`, set the
   controller to `--restart=no`, restart it once, record its new
   `State.StartedAt`, and verify `/readyz`. Do not restart or replace Zoomies,
   Grafana or Gitea.
2. Create an empty temporary organization runner group (for example
   `mjobs-protected-main-integration`). Read back selected-repository access
   for `M-TechLabs/MJobs` and selected-workflow access for exactly
   `M-TechLabs/MJobs/.github/workflows/local-runner-main-integration.yml@refs/heads/main`.
   Require workflow restrictions before enabling public-repository access.
   Leave the Default group, hosted workflows and existing benchmark group
   unchanged.
3. Provision a fresh disposable checkout at
   `/opt/mjobs-main-integration/source` from that exact protected-main SHA
   with full, non-shallow history and no owner credentials, a prebuilt SPA at
   `apps/web/dist/index.html` from the same commit, and Chromium staged at
   `/opt/mjobs-main-integration/chromium`. Provision Python 3.12 with the
   pinned requirements, PostgreSQL 17 client tools and a disposable PostgreSQL
   17 and Redis 7 per runner with the databases and SCRAM/TCP requirements from
   that commit's `integration.yml`; keep the Docker socket and unrelated host
   mounts out of the runner. Provide writable test output space. The source
   checkout, databases and outputs must be fresh for each attempt.
4. Register exactly two ephemeral JIT runners in the temporary group with
   labels `self-hosted`, `linux`, `x64`, `mjobs-current-main-integration` and
   one fresh `mjobs-main-route-<32 hex>` label, with no refill. Verify both
   runners' group membership and names, then dispatch this workflow on
   protected `main` once with `runner_label`, `expected_runners` and
   `expected_main_sha`. The controller's two JIT attempts and the fixed
   two-job matrix are the whole attempt.
5. On success, failure or timeout, identify the exact run from the dispatch
   record, cancel any outstanding run, remove only this attempt's runners and
   temporary group, tear down owned fixtures, verify organization/repository
   runner inventories are zero and the host Docker inventory matches the
   pre-run inventory, confirm Gitea remains running and Grafana active runners
   return to zero, then restore the saved controller restart policy without
   restarting the controller.

## Preflight and telemetry

Before dispatch, confirm the exact protected-main SHA and that the temporary
group is restricted to the exact trusted workflow at
`refs/heads/main`, no other queued job can consume the fresh route label, the
runner image matches the qualified runtime, and the workflow file on protected
`main` matches this reviewed revision. Record the approved validation request,
protected-main SHA, workflow identity and both expected runner names before
dispatch.

For each job, record:

- GitHub run ID and URL, job ID and URL, exact `runner_id` and `runner_name`,
  and the job's `runner_group`.
- GitHub job `created_at`, `started_at` and `completed_at`; report queue time
  as `started_at - created_at` and job execution time as
  `completed_at - started_at`, separately from local provisioning time.
- The emitted `MJOBS_WORKLOAD_RUNNER=...` line, the UTC `MJOBS_SHARD_START` and
  `MJOBS_SHARD_FINISH` timestamps, and the
  `MJOBS_SHARD_VERIFIED=<sha> index=<1|2> count=8 manifest_sha256=<digest>`
  line. The shard time is `MJOBS_SHARD_FINISH - MJOBS_SHARD_START`.
- Zoomies' exact runner-to-job attribution and Grafana's busy-runner
  transition from 2 to 1 to 0, with active runners back at 0 after teardown.
- Scoped cleanup evidence: temporary group and pool removed, organization and
  repository runner counts zero, host Docker inventory unchanged, Gitea
  running, and controller restart policy restored on the rearmed process.

Count the workload as offloaded only when a corresponding optional hosted job
would otherwise have been submitted. Report partial or failed shards and any
remaining dependency honestly; this workload is not release, production,
submission or hosted CI acceptance.
