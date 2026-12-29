# Local runner operations

See the [deployment bundle](../../ops/local-runners/deploy/README.md) for stack
configuration, local secret inputs and persistent state. The current Windows
deployment directory is `H:\DEV\mjobs-zoomies-observability`. Use deployed paths
for host operations and the [routing runbook](LOCAL_RUNNERS.md) for workflow
eligibility.

| Service or log | Location |
| --- | --- |
| Zoomies controller | `https://127.0.0.1:18182` |
| Grafana dashboard | `http://127.0.0.1:18183` |
| Prometheus | `http://prometheus:9090` on the Compose network |
| Watchdog log | `watchdog.log` in the deployment directory |
| Runner image log | `runner-image.log` in the deployment directory |

## Scheduled tasks

Both tasks start at logon. The current task actions use the host's quiet
launcher and append output to the log files above.

| Scheduled task | Script invocation |
| --- | --- |
| `MTL local runner watchdog` | `H:\DEV\mjobs-zoomies-observability\watchdog.ps1` |
| `MTL local runner image rebuild` | `H:\DEV\mjobs-runner-image\ops\local-runners\ensure-runner-image.ps1 -PollSeconds 1800` |

The scripts provide these install commands for an approved setup. They
register or replace and immediately start their tasks. The script installers
register direct PowerShell actions. The deployed quiet launcher and log
redirection require separate host configuration. The watchdog installer also
sets both routing switches to `mtl-local`. For a routine reboot, check the
existing tasks instead of reinstalling them.

```powershell
pwsh -NoProfile -File 'H:\DEV\mjobs-zoomies-observability\watchdog.ps1' -Install
pwsh -NoProfile -File 'H:\DEV\mjobs-runner-image\ops\local-runners\ensure-runner-image.ps1' -Install -PollSeconds 1800
```

## Start after a reboot

1. Sign in to the operator account and let Docker Desktop and its Linux engine
   finish starting. Check that the `mjobs-runner-ops` project comes up under its
   restart policies. If the stack was intentionally stopped or is missing,
   confirm the intended host state before starting it from the deployment folder.
2. Verify Zoomies reports `healthy`, Prometheus and Grafana are running,
   and Grafana's health response reports `database: ok`. Check the Grafana
   dashboard for recent samples to confirm the Prometheus scrape path.
3. Check that both logon tasks are running with the expected actions. Review
   the two local logs for startup errors and progress on their normal cadence.
4. Read the organization runner list and repository variables. Confirm
   `mtl-local` and `mtl-local-large` status and busy counts against the
   expected pool state. A heartbeat of `0` or a past epoch routes new runs
   hosted. A future heartbeat allows local routing only when the matching
   switch is exactly `mtl-local` and the workflow guards pass.

```powershell
docker ps --filter 'label=com.docker.compose.project=mjobs-runner-ops' --format 'table {{.Names}}\t{{.Status}}'
Invoke-RestMethod 'http://127.0.0.1:18183/api/health'
Get-ScheduledTask -TaskName 'MTL local runner watchdog','MTL local runner image rebuild' |
    Select-Object TaskName, State, Actions
gh api --paginate 'orgs/M-TechLabs/actions/runners?per_page=100' --jq '.runners[] | select(any(.labels[]; .name == "mtl-local" or .name == "mtl-local-large")) | {name,status,busy,labels:[.labels[].name]}'
gh variable get MJOBS_LOCAL_UNTIL --repo M-TechLabs/MJobs
gh variable get MJOBS_LOCAL_DOCKER_UNTIL --repo M-TechLabs/MJobs
gh variable get MJOBS_PYTHON_RUNS_ON --repo M-TechLabs/MJobs
gh variable get MJOBS_INTEGRATION_RUNS_ON --repo M-TechLabs/MJobs
[DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
```

## Image lifecycle and retention

The image task checks `origin/main` every 1,800 seconds. A recipe, lockfile or
action pin change can produce the next numeric image tag. Changing either
pool's configured image is a separate approved operation. Each runner takes
one job and is then replaced. The large pool runs its own privileged Docker
daemon using `mtl-local-dind:27-2`.

Dylan's 2026-12-25 retention decision for `mtl-local-runner:ubuntu-2404-`
keeps `-8` and `-9` for rollback and `-10` as the active tag at the time of
the decision. The `-1` through `-7` tags and `recipe-check` were removed after
a reference check. Preserve volumes, build cache and containers unless Dylan
explicitly approves their cleanup. Docker can free space inside its WSL disk
while the backing VHDX still occupies the same space on `C:`. Restarting WSL
alone does not guarantee the VHDX will shrink. Leave WSL running and get
Dylan's approval before any storage reclamation.

## Troubleshooting

- **Heartbeat write TLS timeout.** A transient write failure can leave the
  previous heartbeat in effect. The watchdog reevaluates writes on each
  eligible pool tick. Check `watchdog.log` and read the variable back after
  the next tick. If failures persist, check the task's GitHub CLI session and
  connectivity from the operator account. The host-only retry and alerting
  proposal is at
  `H:\DEV\MJobs-campaign\handoffs\runner-watchdog-retry-alerting-proposal.md`.
- **Pool offline or saturated.** The light pool needs one free runner. The
  large pool needs all three online and idle. The watchdog clears an offline
  pool's heartbeat after two empty checks, and an unattended heartbeat
  expires on its own. Newly evaluated jobs then route hosted. Already queued
  jobs keep their original labels. See the [routing limits](LOCAL_RUNNERS.md#limits)
  for stale-run recovery and the merge-group timeout.
- **Image mismatch.** Compare the configured pool tag with the image on the
  runner container and check `runner-image.log`. A successful build leaves
  the pool on its configured tag until the operator switches it. If only the
  baked dependency inputs differ from the job checkout, CI uses its normal
  install step. See the [image lifecycle](../../ops/local-runners/image/README.md#automatic-rebuilds-and-tags).
- **Runner disappears.** An ephemeral runner normally leaves after its job.
  Check the Zoomies pool view and organization runner list for a replacement.
  Use the Zoomies service logs and watchdog log to distinguish a persistent
  registration or startup failure from normal turnover.

The separate host evidence log is
`H:\DEV\MJobs-campaign\handoffs\runner-speed-log.md`. Keep it on the host.
