# Local CI runners (mtl-local)

Owner decision 2026-12-23: only the CI `Python / unit and integrity` job may run on M-TechLabs
organization runners on MulattoTechBox, for same-repository pull requests. Merge groups stay
hosted until recovering a stuck merge group run is solved (follow-up). The public-repository
and fork risk is accepted. Fork workflows from outside contributors need approval before they run.
Every other job stays GitHub-hosted: the small host cannot carry them inside the merge queue window.

## Routing

The job takes local labels only when all of these hold; anything else is GitHub-hosted:

- it is a pull request from this repository (written in the job's `runs-on`);
- `MJOBS_PYTHON_RUNS_ON` is exactly `mtl-local` (manual switch);
- `MJOBS_LOCAL_UNTIL`, an epoch time, is in the future and at most an hour ahead (heartbeat).

The `changes` job checks the last two (`tools/ci/local_route.py`). `ops/local-runners/watchdog.ps1`
writes the heartbeat 15 minutes ahead while a `mtl-local` runner is online, and sets it to 0 when
none is, or for 30 minutes after a local job has waited 10 minutes in the queue. If the host or the
watchdog stops, the heartbeat expires by itself within 15 minutes. No secret is involved.

## Runners

Zoomies pool `zoomies-mtl-local`: five ephemeral runners, 2 vCPU and 4 GB each, no Docker, pool
cache off. The `mtl-local-large` pool is disabled. A job that needs Docker or service containers
cannot run on these runners.

## Limits

- Jobs already queued keep the labels they were created with. The watchdog force-cancels and
  re-runs stuck pull request runs, which then read the expired heartbeat. It retries five times and
  then logs the run ID to re-run by hand.
- With the watchdog or host down, nothing re-runs anything. Jobs queued before the heartbeat expired
  stay queued until someone re-runs the whole run (GitHub gives up after 24 hours).
- "Re-run failed jobs" reuses the earlier routing answer. Re-run all jobs to decide again.

## Start after a reboot

Docker Desktop must be running. Run `pwsh -File ops/local-runners/watchdog.ps1 -Install` once from
a checkout that stays in place. It sets `MJOBS_PYTHON_RUNS_ON` to `mtl-local`, and the scheduled
task then starts at each logon.

## Turn local runners off

`gh variable set MJOBS_PYTHON_RUNS_ON --repo M-TechLabs/MJobs --body hosted`, then re-run any
queued runs. The watchdog never changes this variable.
