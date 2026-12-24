# Keeps each local pool's heartbeat variable ahead of the clock while it can take jobs.
# When this host or the watchdog stops, the heartbeats expire and new runs go GitHub-hosted.
# MJOBS_PYTHON_RUNS_ON and MJOBS_INTEGRATION_RUNS_ON are the manual switches: -Install sets them to
# mtl-local, and the loop never changes them. Uses the signed-in gh CLI; reads, stores and prints
# no token.
#   pwsh -File watchdog.ps1            run the loop
#   pwsh -File watchdog.ps1 -Once      one check
#   pwsh -File watchdog.ps1 -Install   turn local routing on and start at every logon
param([switch]$Once, [switch]$Install, [int]$PollSeconds = 60,
    [int]$MaxWaitMinutes = 10, [int]$HoldMinutes = 30)

$Repo = 'M-TechLabs/MJobs'
# Heartbeats hold epoch seconds; 0 means hosted. A pool is offered only while enough of it is free, so
# a busy PC sends the next run to GitHub. The Docker pool's jobs are few and long: it needs all three
# runners online and idle, and is checked every 20 seconds so it is offered again sooner once the pool
# frees up. Slower timings (the light pool's 3-check wait, both pools' two-empty-check fallback, the
# 3-minute backlog scan and the 30-minute hold) stay on their original clocks.
$Lifetime = 900                    # written this far ahead
$Refresh = 600                     # rewritten once less than this remains
$BacklogCheckMinutes = 3
$Pools = @(
    @{ Label = 'mtl-local'; Heartbeat = 'MJOBS_LOCAL_UNTIL'; Workflow = 'ci.yml'; Events = @('pull_request');
       NeedsAll = $false; RequiredOnline = 0; CheckSeconds = $PollSeconds; IdleChecksRequired = 3; MissCheckSeconds = $PollSeconds },
    @{ Label = 'mtl-local-large'; Heartbeat = 'MJOBS_LOCAL_DOCKER_UNTIL'; Workflow = 'integration.yml'; Events = @('pull_request', 'workflow_dispatch');
       NeedsAll = $true; RequiredOnline = 3; CheckSeconds = [Math]::Min(20, $PollSeconds); IdleChecksRequired = 1; MissCheckSeconds = $PollSeconds }
)
$LoopSeconds = ($Pools | ForEach-Object { $_.CheckSeconds } | Measure-Object -Minimum).Minimum

foreach ($pool in $Pools) {
    $pool.Misses = 0
    $pool.Busy = $false
    $pool.IdleChecks = 0
    $pool.HoldUntil = [DateTimeOffset]::MinValue
    $pool.Retry = @{}   # run id -> failed attempts
    $pool.NextCheck = [DateTimeOffset]::MinValue
    $pool.NextMissCheck = [DateTimeOffset]::MinValue
    $pool.NextBacklogCheck = [DateTimeOffset]::MinValue
}

# Runs of this pool's workflow with a job that has waited longer than MaxWaitMinutes.
function Get-StaleLocalRuns($pool, [DateTimeOffset]$Now) {
    $limit = $Now.AddMinutes(-$MaxWaitMinutes)
    $filter = '.jobs[] | select(.status == "queued" and any(.labels[]; . == "' + $pool.Label + '")) | .created_at | fromdate'
    foreach ($event in $pool.Events) {
        foreach ($status in 'queued', 'in_progress') {
            $runs = @(gh api "repos/$Repo/actions/workflows/$($pool.Workflow)/runs?event=$event&status=$status&per_page=50" --jq '.workflow_runs[].id')
            foreach ($id in $runs) {
                $waiting = @(gh api "repos/$Repo/actions/runs/$id/jobs?per_page=100" --jq $filter)
                if ($waiting | Where-Object { [DateTimeOffset]::FromUnixTimeSeconds([long]$_) -lt $limit }) { $id }
            }
        }
    }
}

# A queued job keeps its labels, but a re-run of the whole run reads the heartbeat again.
# Returns $true only when GitHub accepted the re-run.
function Restart-OnHosted($id) {
    $status = gh run view $id --repo $Repo --json status --jq .status
    if ($LASTEXITCODE -ne 0) { return $false }
    if ($status -ne 'completed') {
        # force-cancel also stops the always() gate, so the run completes promptly.
        gh api -X POST "repos/$Repo/actions/runs/$id/force-cancel" | Out-Null
        if ($LASTEXITCODE -ne 0) { return $false }
        foreach ($attempt in 1..30) {
            Start-Sleep -Seconds 10
            $status = gh run view $id --repo $Repo --json status --jq .status
            if ($status -eq 'completed') { break }
        }
        if ($status -ne 'completed') { return $false }
    }
    gh run rerun $id --repo $Repo
    return $LASTEXITCODE -eq 0
}

# Runs every pool whose check interval has elapsed. Large checks use a 20-second interval; the light
# pool and the shared safety timers keep their original clocks.
function Invoke-WatchdogIteration {
    param($Pools, [DateTimeOffset]$Now, [switch]$Once)

    $due = @($Pools | Where-Object { $Now -ge $_.NextCheck })
    if ($due.Count -eq 0) { return }

    # One "labels busy" line per online runner, across every page.
    $runners = @(gh api --paginate 'orgs/M-TechLabs/actions/runners?per_page=100' --jq '.runners[] | select(.status == "online") | "\([.labels[].name] | join(",")) \(.busy)"')
    if ($LASTEXITCODE -ne 0) {
        Write-Warning 'Runner lookup failed; heartbeats left to expire.'
        return
    }

    foreach ($pool in $due) {
        $pool.NextCheck = $Now.AddSeconds($pool.CheckSeconds)
        $mine = @($runners | Where-Object { ($_ -split ' ')[0] -split ',' -contains $pool.Label })
        $online = $mine.Count
        $busy = @($mine | Where-Object { $_ -like '* true' }).Count

        # Each pool keeps its own 3-minute backlog clock; the faster large-pool loop must not
        # shorten it. A waiting job is stuck only if nothing will take it. Behind busy runners it
        # waits its turn.
        if ($Now -ge $pool.NextBacklogCheck) {
            $pool.NextBacklogCheck = $Now.AddMinutes($BacklogCheckMinutes)
            if ($online -eq 0) {
                foreach ($id in @(Get-StaleLocalRuns $pool $Now)) {
                    $pool.HoldUntil = $Now.AddMinutes($HoldMinutes)
                    if (-not $pool.Retry.ContainsKey($id)) { $pool.Retry[$id] = 0 }
                }
            }
        }

        # Ephemeral runners re-register between jobs: fall back only after two empty checks on the
        # original 60-second clock, even though the large pool polls runners faster.
        if ($Now -ge $pool.NextMissCheck) {
            $pool.NextMissCheck = $Now.AddSeconds($pool.MissCheckSeconds)
            $pool.Misses = if ($online -gt 0) { 0 } else { $pool.Misses + 1 }
        }
        elseif ($online -gt 0) {
            $pool.Misses = 0
        }

        # The large pool takes jobs only with all three runners online and none busy. When none is
        # online, the two-empty-check fallback above still decides, as before.
        $full = if ($pool.NeedsAll) {
            $busy -gt 0 -or ($online -gt 0 -and $online -lt $pool.RequiredOnline)
        }
        else {
            $online -gt 0 -and $busy -ge $online
        }
        # After the pool was full, require free checks: three for the light pool, one for large,
        # because queued jobs take a moment to reach a new runner.
        if ($full) { $pool.Busy = $true; $pool.IdleChecks = 0 }
        elseif ($pool.Busy -and $online -gt 0 -and ++$pool.IdleChecks -ge $pool.IdleChecksRequired) { $pool.Busy = $false }
        $held = $Now -lt $pool.HoldUntil
        $nowUnix = $Now.ToUnixTimeSeconds()
        $until = 0L
        [void][long]::TryParse("$(gh variable get $pool.Heartbeat --repo $Repo 2>$null)", [ref]$until)
        $wanted = $null   # nothing to write
        $expired = $false
        if ($held -or $pool.Busy -or $pool.Misses -ge 2 -or ($Once -and $pool.Misses -gt 0)) {
            if ($until -ne 0) { $wanted = 0L } else { $expired = $true }
        }
        elseif ($pool.Misses -eq 0 -and $until - $nowUnix -lt $Refresh) { $wanted = $nowUnix + $Lifetime }
        if ($null -ne $wanted) {
            gh variable set $pool.Heartbeat --repo $Repo --body "$wanted"
            if ($LASTEXITCODE -eq 0) {
                $expired = $wanted -eq 0
                Write-Host "$($Now.ToString('o')) $($pool.Label) online=$online busy=$busy $($pool.Heartbeat)=$wanted"
            }
        }
        # Only once the heartbeat reads expired, so the re-run cannot pick local again.
        if ($expired) {
            foreach ($id in @($pool.Retry.Keys)) {
                if ((Restart-OnHosted $id) -contains $true) {
                    Write-Host "$($Now.ToString('o')) re-ran stuck run $id on hosted"
                    $pool.Retry.Remove($id)
                }
                elseif (++$pool.Retry[$id] -ge 5) {
                    Write-Warning "Run $id is still stuck after 5 attempts. Re-run it by hand: gh run rerun $id --repo $Repo"
                    $pool.Retry.Remove($id)
                }
                else { Write-Warning "Could not re-run $id (attempt $($pool.Retry[$id])); will retry." }
            }
        }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    if ($Install) {
        foreach ($switch in 'MJOBS_PYTHON_RUNS_ON', 'MJOBS_INTEGRATION_RUNS_ON') {
            gh variable set $switch --repo $Repo --body 'mtl-local'
            if ($LASTEXITCODE -ne 0) { throw "Could not set $switch." }
        }
        $action = New-ScheduledTaskAction -Execute (Get-Command pwsh).Source -Argument "-NoProfile -WindowStyle Hidden -File `"$PSCommandPath`""
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
        $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
        Register-ScheduledTask -TaskName 'MTL local runner watchdog' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
        Start-ScheduledTask -TaskName 'MTL local runner watchdog'
        return
    }

    while ($true) {
        Invoke-WatchdogIteration -Pools $Pools -Now ([DateTimeOffset]::UtcNow) -Once:$Once
        if ($Once) { return }
        Start-Sleep -Seconds $LoopSeconds
    }
}
