# Local CI runners (mtl-local)

Owner decision 2026-12-23: only the CI `Python / unit and integrity` job may run on M-TechLabs
organization runners on MulattoTechBox, for same-repository pull requests. Merge groups stay
hosted until recovering a stuck merge group run is solved (follow-up). The public-repository
and fork risk is accepted. Fork workflows from outside contributors need approval before they run.
Every other job stays GitHub-hosted: the small host cannot carry them inside the merge queue window.

## Routing

The job takes local labels only when `MJOBS_PYTHON_RUNS_ON` is exactly `mtl-local`; unset or any
other value means GitHub-hosted. `ops/local-runners/watchdog.ps1` sets `mtl-local` while a
`mtl-local` runner is online, and `hosted` when none is, or for 30 minutes after a local job has
waited 10 minutes in the queue.

## Runners

Zoomies pool `zoomies-mtl-local`: five ephemeral runners, 2 vCPU and 4 GB each, no Docker, pool
cache off. The `mtl-local-large` pool is disabled. A job that needs Docker or service containers
cannot run on these runners.

## Limits

- The watchdog runs on the runner host. If the host powers off or loses its network while the
  variable says `mtl-local`, new jobs queue. Fall back by hand from any machine:
  `gh variable delete MJOBS_PYTHON_RUNS_ON --repo M-TechLabs/MJobs`, then re-run the queued runs.
- Jobs already queued keep the labels they were created with. The watchdog force-cancels and
  re-runs stuck pull request runs, which then read the hosted value. It retries five times and then
  logs the run ID to re-run by hand.
- With the watchdog or host down, nothing re-runs anything: queued pull request jobs stay queued
  (GitHub gives up after 24 hours) until someone deletes the variable and re-runs them.

## Start after a reboot

Docker Desktop must be running. Run `pwsh -File ops/local-runners/watchdog.ps1 -Install` once from
a checkout that stays in place; the scheduled task then starts at each logon.

## Turn local runners off

Stop the `MTL local runner watchdog` scheduled task, then delete the variable as above.
