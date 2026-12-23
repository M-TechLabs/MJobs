# Keeps the MJOBS_LOCAL_UNTIL heartbeat ahead of the clock while local runners can take jobs.
# When this host or the watchdog stops, the heartbeat expires and new runs go GitHub-hosted.
# MJOBS_PYTHON_RUNS_ON is the manual switch: -Install sets it to mtl-local, and the loop never
# changes it. Uses the signed-in gh CLI; reads, stores and prints no token.
#   pwsh -File watchdog.ps1            run the loop
#   pwsh -File watchdog.ps1 -Once      one check
#   pwsh -File watchdog.ps1 -Install   turn local routing on and start at every logon
param([switch]$Once, [switch]$Install, [int]$PollSeconds = 60,
    [int]$MaxWaitMinutes = 10, [int]$HoldMinutes = 30)

$Repo = 'M-TechLabs/MJobs'
$Heartbeat = 'MJOBS_LOCAL_UNTIL'   # epoch seconds; 0 means hosted
$Lifetime = 900                    # written this far ahead
$Refresh = 600                     # rewritten once less than this remains

if ($Install) {
    gh variable set MJOBS_PYTHON_RUNS_ON --repo $Repo --body 'mtl-local'
    if ($LASTEXITCODE -ne 0) { throw 'Could not set MJOBS_PYTHON_RUNS_ON.' }
    $action = New-ScheduledTaskAction -Execute (Get-Command pwsh).Source -Argument "-NoProfile -WindowStyle Hidden -File `"$PSCommandPath`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName 'MTL local runner watchdog' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName 'MTL local runner watchdog'
    return
}

# Pull request runs with a job that has waited for a local runner longer than MaxWaitMinutes.
# Only pull requests are routed locally; merge groups are always hosted.
function Get-StaleLocalRuns {
    $limit = [DateTimeOffset]::UtcNow.AddMinutes(-$MaxWaitMinutes)
    foreach ($status in 'queued', 'in_progress') {
        $runs = @(gh api "repos/$Repo/actions/workflows/ci.yml/runs?event=pull_request&status=$status&per_page=50" --jq '.workflow_runs[].id')
        foreach ($id in $runs) {
            $waiting = @(gh api "repos/$Repo/actions/runs/$id/jobs?per_page=100" --jq '.jobs[] | select(.status == "queued" and any(.labels[]; . == "mtl-local")) | .created_at | fromdate')
            if ($waiting | Where-Object { [DateTimeOffset]::FromUnixTimeSeconds([long]$_) -lt $limit }) { $id }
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

$misses = 0
$holdUntil = [DateTimeOffset]::MinValue
$retry = @{}   # run id -> failed attempts
$nextBacklogCheck = [DateTimeOffset]::MinValue
while ($true) {
    # One output line per online mtl-local runner, across every page.
    $names = @(gh api --paginate 'orgs/M-TechLabs/actions/runners?per_page=100' --jq '.runners[] | select(.status == "online" and any(.labels[]; .name == "mtl-local")) | .name')
    if ($LASTEXITCODE -eq 0) {
        $online = $names.Count
        if ([DateTimeOffset]::UtcNow -ge $nextBacklogCheck) {
            $nextBacklogCheck = [DateTimeOffset]::UtcNow.AddMinutes(3)
            foreach ($id in @(Get-StaleLocalRuns)) {
                $holdUntil = [DateTimeOffset]::UtcNow.AddMinutes($HoldMinutes)
                if (-not $retry.ContainsKey($id)) { $retry[$id] = 0 }
            }
        }
        # Ephemeral runners re-register between jobs: fall back only after two empty checks.
        $misses = if ($online -gt 0) { 0 } else { $misses + 1 }
        $held = [DateTimeOffset]::UtcNow -lt $holdUntil
        $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $until = 0L
        [void][long]::TryParse("$(gh variable get $Heartbeat --repo $Repo 2>$null)", [ref]$until)
        $wanted = $null   # nothing to write
        $expired = $false
        if ($held -or $misses -ge 2 -or ($Once -and $misses -gt 0)) {
            if ($until -ne 0) { $wanted = 0L } else { $expired = $true }
        }
        elseif ($misses -eq 0 -and $until - $now -lt $Refresh) { $wanted = $now + $Lifetime }
        if ($null -ne $wanted) {
            gh variable set $Heartbeat --repo $Repo --body "$wanted"
            if ($LASTEXITCODE -eq 0) {
                $expired = $wanted -eq 0
                if ($expired) { Write-Host "$(Get-Date -Format o) online=$online -> hosted" }
            }
        }
        # Only once the heartbeat reads expired, so the re-run cannot pick local again.
        if ($expired) {
            foreach ($id in @($retry.Keys)) {
                if ((Restart-OnHosted $id) -contains $true) {
                    Write-Host "$(Get-Date -Format o) re-ran stuck run $id on hosted"
                    $retry.Remove($id)
                }
                elseif (++$retry[$id] -ge 5) {
                    Write-Warning "Run $id is still stuck after 5 attempts. Re-run it by hand: gh run rerun $id --repo $Repo"
                    $retry.Remove($id)
                }
                else { Write-Warning "Could not re-run $id (attempt $($retry[$id])); will retry." }
            }
        }
    }
    else { Write-Warning 'Runner lookup failed; heartbeat left to expire.' }
    if ($Once) { return }
    Start-Sleep -Seconds $PollSeconds
}
