# Local CI runners (mtl-local)

Owner decision 2026-12-23: MJobs Linux CI, including pull requests and merge groups, may run on
M-TechLabs organization runners on MulattoTechBox. The public-repository and fork risk is accepted.
Fork workflows from outside contributors need approval before they run.

## Routing

Routed jobs use `runs-on: ${{ vars.MJOBS_LINUX_RUNS_ON == 'mtl-local' && fromJSON('["self-hosted","linux","x64","mtl-local"]') || 'ubuntu-24.04' }}`.
Only the value `mtl-local` selects the local runners; unset or any other value means GitHub-hosted.
`ops/local-runners/watchdog.ps1` sets `mtl-local` while at least one `mtl-local` runner is online,
and `hosted` otherwise.

Stays hosted: the integration shards (owner decision 2026-12-23; they are slow on this host), the Compose end-to-end and Codespaces jobs (web tests time out
inside nested Docker here), `CI / required` (it waits for sibling checks and would hold a local runner while they
queue), Windows jobs (`fleet-control.yml`), release, Pages, deployment candidate, DeepSeek review,
verification comment and PR triage workflows.

## Limits

- The watchdog runs on the runner host. If the host powers off or loses its network while the
  variable points local, new jobs queue. Fall back by hand from any machine:
  `gh variable delete MJOBS_LINUX_RUNS_ON --repo M-TechLabs/MJobs`, then re-run the queued runs.
- Jobs already queued keep the labels they were created with.

## Start after a reboot

Docker Desktop must be running. Run `pwsh -File ops/local-runners/watchdog.ps1 -Install` once;
the scheduled task then starts at each logon.

## Turn local runners off

Stop the `MTL local runner watchdog` scheduled task, then delete the variable as above.
