# Local CI command wrapper (Stage 1)

Stage 1 of `H:/DEV/MJobs-campaign/handoffs/local-ci-staged-plan-20261223.md`.
One command runs a real workflow job on this PC without touching GitHub routing
or the live runners.

```powershell
python -m tools.dev.local_ci --list
python -m tools.dev.local_ci <job> [--shard N] [--engine auto|act|direct|direct-dind]
```

Run jobs in the Stage 1 order, one heavy job at a time:

1. `fleet` (alias `windows`) and `python`
2. `web`, `scoring`, `ai-settings`, `browser` (nightly browser regression)
3. `policy` (`repository`), `scope`, `secret-scan`, `docs`
4. one `integration` shard: `python -m tools.dev.local_ci integration --shard 0`
5. `compose` and `devcontainer`
6. optional Docker build-only jobs: `deployment`, `release`

## Prerequisites

- Docker Desktop is running.
- Runner image `mtl-local-runner:ubuntu-2404-5` exists locally (owned by the
  runner image work; override with `--image` or `MJOBS_LOCAL_CI_IMAGE`).
- Private daemon image `mtl-local-dind:27-1` exists locally for `compose`,
  `devcontainer`, `deployment` and `release` (override with `--dind-image`).
- The free `act` release (tested with v0.2.99) is at
  `%LOCALAPPDATA%\Programs\act\act.exe`, on `PATH`, or passed with `--act-path`.
- PyYAML is available to the host Python used to read workflow files.

`act` is only used locally. It is not committed, and the wrapper reads the real
workflow files in `.github/workflows/`.

## Engines

- **act** (`python`, `web`, `browser`, `policy`, `scope`, `secret-scan`): runs
  the workflow job in the runner image through
  `act workflow_dispatch`, with `--pull=false`, `--container-daemon-socket -`
  (the host Docker socket is never mounted into the job) and
  `--container-options-policy restrict`. The local staged worktree is copied in
  with LF line endings matching a Linux checkout, and `actions/checkout` is
  skipped by act so unpushed commits are tested. `--no-cache-server` skips the
  shared cache service (Stage 2 bakes packages into the image instead). A short
  lived host-network relay container lets `actions/upload-artifact` reach act's
  loopback-only artifact server on Docker Desktop; it has no mounts and is
  removed after the job.
- **Windows host** (`fleet`/`windows`): runs the workflow's PowerShell and Node
  steps directly on Windows without a VM. Only use this for trusted code. If a
  `github.token` or `secrets.*` step is present it is skipped and reported, never
  supplied.
- **direct** (`docs`, `scoring`, `ai-settings`): runs the workflow job's own
  steps in the runner image. Steps whose actions cannot be reproduced locally
  (`actions/checkout` reuse of the staged worktree, artifact upload/download)
  are reported as `SKIPPED`, never `PASS`; job-level and step-level `if`
  conditions are evaluated (a false job condition makes the run `SKIPPED`), and
  `timeout-minutes` on jobs and steps is enforced (a timeout is `TIMEOUT`/`FAIL`,
  never `PASS`). Use `--event-ref refs/heads/main` only when a job's guard, such
  as the deployment candidate `if`, requires a simulated dispatch ref.
  `scoring` and `ai-settings` use this engine because
  their workflow checks out with an explicit ref expression and act would fetch
  an unpushed commit from GitHub.
- **direct with private Docker daemon** (`integration`, `compose`,
  `devcontainer`, `deployment`, `release`): runs the job container on a private Docker network
  with `DOCKER_HOST` pointing at a disposable privileged `mtl-local-dind:27-1`
  container. The host Docker daemon/socket is never passed into the job.
  `integration` uses this engine because act 0.2.99 leaves
  `strategy.job-total` empty when selecting one matrix value, which would break
  the workflow's `SHARD_COUNT`; PostgreSQL and Redis run from the workflow's
  `services:` inside that temporary private daemon as bounded, loopback-only,
  non-restarting containers. The privileged daemon container carries one-run
  ownership labels and the one-hour lease and is removed after the run.
  Build-only jobs never push or sign, and online GitHub check/readiness steps are
  skipped because no GitHub token is supplied.
- **auto** (default for act jobs): runs act; if act times out (`--act-timeout`,
  default 3600 seconds) or reports an act infrastructure failure, the wrapper
  falls back to the direct engine for that job. Test failures are not retried by
  a different engine.

### Limits and isolation

- Direct job container: `--cpus 2` / `--memory 4g` default, `--pids-limit 2048`,
  `--restart no`, one-run labels and one-hour lease; `--cpus`/`--memory` may be
  raised when the owner approves extra CPU for a test run.
- Private Docker daemon: temporary privileged `mtl-local-dind:27-1` container,
  `--dind-cpus 2` / `--dind-memory 4g` default, `--restart no`, one-run labels
  and one-hour lease, removed after the run; no host socket is mounted.
- Workflow `services:` (for example `integration` PostgreSQL/Redis): 1 CPU /
  512 MB, `--pids-limit 256`, `--security-opt no-new-privileges`, `--restart no`,
  loopback-only published ports, one-run labels; inside the private daemon for
  `integration`, or bounded host-side containers if used without a private daemon.
- act job container: `--cpus 2` / `--memory 4g` default via
  `--container-options`, `--act-timeout 3600`, `--no-cache-server`, no host
  Docker socket. act artifact relay: 0.25 CPU / 128 MB, removed after the job.
- Windows host job: no VM or container; trusted code only; job timeout-minutes
  enforced; child process receives only the minimal allowlisted Windows
  environment plus workflow variables, never the full host environment.
- All direct/DinD/service/relay resources carry exact-ID/token cleanup and a
  detached one-hour watchdog; act containers use `--rm`.

## Safety

- Trust boundary: run only code you own or have reviewed. The `fleet` job runs
  directly on Windows; do not use this wrapper for untrusted pull requests.
- Never pass the host Docker socket into a job: act uses
  `--container-daemon-socket -`; direct jobs get a private daemon instead.
- One heavy job at a time: an OS file lock under
  `%LOCALAPPDATA%\mjobs-local-ci\` refuses a second job. `--wait` waits.
- Small runners are protected: before a heavy job the wrapper checks the five
  `zoomies-2vcpu-4gb-*` containers for `Runner.Worker` or CPU above 10% and
  refuses only when all five are serving jobs, matching the Stage 1 plan
  ("only when the five runners are not all busy"). If fewer than five runner
  containers are present, the check records the observed load and proceeds
  under the same 2-CPU job cap. `--ignore-runner-load` overrides the check.
  The wrapper never stops or changes the runner containers.
- Container resource limits are listed above (`--cpus`, `--memory`,
  `--dind-cpus`, `--dind-memory`); `--act-timeout` bounds act.
- Every service, job container, private daemon and network created by the direct
  engine carries ownership labels (`com.mjobs.local-ci.owner=local-ci`,
  `.job`, `.token`, `.expires`). Cleanup verifies the exact container/network ID
  and token before removing it. A detached watchdog removes them at the
  one-hour lease if the wrapper is killed. Unproven cleanup reports
  `MANUAL_REVIEW_REQUIRED` and exits 3.
- No secrets, settings, rulesets, routing, deletes or paid features are changed.
  act receives empty `--secret-file`, `--var-file`, `--env-file` and
  `--input-file` files and runs from the staged worktree; `.secrets`, `.vars`,
  `.input`, `.env` and `.env.*` (except `.env.example`) are excluded from the
  staged overlay.

## Results and reports

Each run writes:

- `outputs/local-ci/<UTC>-<job>.json`: head/base, engine attempts, result,
  elapsed time, step list, notes and skipped steps.
- `outputs/local-ci/<UTC>-<job>.log`: full command output.
- `outputs/local-ci/artifacts/`: uploaded act artifacts (zip) or copied direct
  job `outputs/` for JUnit test counts.

`--print-plan` stages the worktree and prints the resolved workflow job without
running it. `--keep-stage` keeps the temporary staged clone for inspection.

## Not reproducible locally

The wrapper reports these clearly instead of faking them:

- `dependency-review` (GitHub dependency-review service)
- `pages-deploy` (GitHub Pages deployment)
- `release-publish` (registry publication, attestation and signing)
- `deepseek-review` (PR comment through provider API)
- `triage` (GitHub write/token triage automation)
- `verified-review` (PR comment using GitHub token)
- `ci-required` (aggregate of hosted sibling checks)

The `devcontainer` wrapper runs the job's same `runCmd` in the runner image
with a private Docker daemon; it does not execute the `devcontainers/ci`
action or rebuild injected devcontainer features, so that action's build
fidelity is a known limitation.

## Rollback

Delete `tools/dev/local_ci.py`, its test and this document, and optionally the
local `act` download (`%LOCALAPPDATA%\Programs\act`). No workflow, runner
setting, routing variable or secret depends on them.
