# Local CI runners (mtl-local)

Owner decisions 2026-12-23: the CI Python, web and repository-policy jobs may run on M-TechLabs
organization runners on MulattoTechBox for pull request runs, and the integration shards for pull
request and manual runs. Privileged Docker-capable ephemeral runners are approved. Fork pull
requests never use them. Merge groups stay hosted until recovering a stuck one has been tried live.
Fork workflows from outside contributors need approval before they run; do not approve one that
asks for a local runner.

## Routing

A job takes local labels only when all of these hold; anything else is GitHub-hosted:

- the event and repository guard written in its `runs-on`;
- its switch is exactly `mtl-local`;
- its heartbeat, an epoch time, is in the future and at most an hour ahead.

| Job | Label | Switch | Heartbeat |
|---|---|---|---|
| CI Python, web, repository policy | `mtl-local` | `MJOBS_PYTHON_RUNS_ON` | `MJOBS_LOCAL_UNTIL` |
| Integration shards | `mtl-local-large` | `MJOBS_INTEGRATION_RUNS_ON` | `MJOBS_LOCAL_DOCKER_UNTIL` |

The `changes` job checks switch and heartbeat (`tools/ci/local_route.py`).
`ops/local-runners/watchdog.ps1` writes each heartbeat 15 minutes ahead while its pool can take
jobs: the light pool needs one free runner, the Docker pool needs all of them free, so extra runs go
to GitHub instead of piling up. No secret is involved.

A queued job is treated as stuck only when its pool has no runner online.

A manual integration run is local only when dispatched from `main`; other branches and tags are hosted.

## Runners

| Zoomies pool | Use | Docker |
|---|---|---|
| `zoomies-mtl-local` | light jobs | none |
| `zoomies-mtl-local-large` | jobs that need service containers | own privileged daemon per runner |

Runners are ephemeral, one job each, pool cache off. The host Docker socket is never mounted into a
runner. Sizes are host settings and are tuned there.

The runner image may preinstall the locked Python and npm packages from `origin/main` (see
`ops/local-runners/image/README.md`). Routed jobs skip their install step when the checkout's lock
files match that image manifest and otherwise run the original install command. Rebuilds use the
next numeric image tag and keep previous tags; switching the pools to a new tag is a separate
approved host change, and the Zoomies pool cache stays off.

## Limits

- Jobs already queued keep the labels they were created with. The watchdog force-cancels and
  re-runs stuck runs, which then read the expired heartbeat. It retries five times and then logs the
  run ID to re-run by hand.
- With the watchdog or host down, nothing re-runs anything. Jobs queued before the heartbeat expired
  stay queued until someone re-runs the whole run (GitHub gives up after 24 hours).
- "Re-run failed jobs" reuses the earlier routing answer. Re-run all jobs to decide again.

## Start after a reboot

Docker Desktop must be running. Run `pwsh -File ops/local-runners/watchdog.ps1 -Install` once from
a checkout that stays in place. It sets both switches to `mtl-local`, and the scheduled
task then starts at each logon.

## Turn local runners off

`gh variable set MJOBS_PYTHON_RUNS_ON --repo M-TechLabs/MJobs --body hosted` (and the same for
`MJOBS_INTEGRATION_RUNS_ON`), then re-run any queued runs. The watchdog never changes them.
