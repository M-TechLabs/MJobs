# One-shot local integration benchmark

The manual workflow defaults to integration shard index 1 of 8. After that
pilot passes and its resources are cleaned up, the explicit `pair` mode runs
indices 1 and 2 to verify two concurrent runners. Both modes use commit
`cc318677f74fec734b4781d4670a5bfcbc51c2ea` with the
existing GitHub-hosted jobs for [index 1](https://github.com/M-TechLabs/MJobs/actions/runs/50710220468/job/156479700401)
and [index 2](https://github.com/M-TechLabs/MJobs/actions/runs/50710220468/job/156479700394).
The workflow revision comes from protected `main`. The tested checkout stays
pinned to the earlier commit even after the benchmark workflow is merged.

## Before dispatch

- Independently review the exact workflow on protected `main` and the full
  temporary runner setup. Qualify the integration runtime with Python 3.12, the
  pinned Python dependencies, PostgreSQL client tools and Playwright Chromium.
  The shell smoke pilot's image was qualified for its shell job.
- Provision a disposable checkout at `/opt/mjobs-benchmark/source` with the Git
  history, a prebuilt SPA from that commit, writable test output space and no
  owner credentials. Stage Chromium at `/opt/mjobs-benchmark/chromium`.
- Use a separate disposable PostgreSQL 17, Redis 7 and checkout for each runner. Follow the
  database setup in the pinned commit's integration workflow. The hosted
  comparison used PostgreSQL 17.12 and Redis 7.4.12. Require SCRAM for PostgreSQL
  TCP connections, including loopback. Use an internal network plus the
  reviewed, limited GitHub control-plane proxy. Keep the Docker socket and
  unrelated host file mounts out of the runner.
- Create an empty organization group named `mjobs-protected-main-shard-benchmark`.
  Read back selected-repository access for `M-TechLabs/MJobs` and selected-workflow
  access for exactly
  `M-TechLabs/MJobs/.github/workflows/local-runner-benchmark.yml@refs/heads/main`.
  Require workflow restrictions before enabling public-repository access on this
  group. Check there are no queued benchmark jobs. Keep the Default group and
  existing hosted workflow settings untouched.
- Register one ephemeral JIT runner for the default pilot, or exactly two for
  the explicit `pair` mode. Use the `mjobs-shard-benchmark` label and no refill.
  Verify each runner's group membership, then dispatch the chosen mode on
  `main` once.

## Evidence and cleanup

Record the workflow run ID and each job ID, runner identity and successful
`MJOBS_SHARD_VERIFIED` line. Use GitHub's job `created_at` to `started_at` for
queue time, `started_at` to `completed_at` for job time, and
`MJOBS_SHARD_START` to `MJOBS_SHARD_FINISH` for shard time. Keep local
provisioning time separate.

On success, failure or timeout, cancel any outstanding benchmark run and remove
the temporary runners, the group and owned fixtures. Verify repository and group
runner inventories and compare the host's preexisting Docker entries with the
post-run inventory. Scope any cleanup to the one attempt.
