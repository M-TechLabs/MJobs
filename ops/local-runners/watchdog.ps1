# Flips the MJOBS_LINUX_RUNS_ON repository variable between the local mtl-local runners and
# GitHub-hosted. Uses the signed-in gh CLI; reads, stores and prints no token.
#   pwsh -File watchdog.ps1            run the loop
#   pwsh -File watchdog.ps1 -Once      one check
#   pwsh -File watchdog.ps1 -Install   start at every logon (scheduled task)
param([switch]$Once, [switch]$Install, [int]$PollSeconds = 60,
    [int]$MaxWaitMinutes = 10, [int]$HoldMinutes = 30)

$Repo = 'M-TechLabs/MJobs'
$Variable = 'MJOBS_PYTHON_RUNS_ON'
$Local = 'mtl-local'   # the only value the workflows treat as local
$Hosted = 'hosted'

if ($Install) {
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

# A queued job keeps its labels, but a re-run of the whole run reads the variable again.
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
        $wanted = if ($held) { $Hosted } elseif ($misses -eq 0) { $Local } elseif ($misses -ge 2 -or $Once) { $Hosted } else { $null }
        if ($wanted) {
            $current = gh variable get $Variable --repo $Repo 2>$null
            if ($current -ne $wanted) {
                gh variable set $Variable --repo $Repo --body $wanted
                if ($LASTEXITCODE -eq 0) { Write-Host "$(Get-Date -Format o) online=$online -> $wanted"; $current = $wanted }
            }
            # Only after the variable reads hosted, so the re-run cannot pick local again.
            if ($current -eq $Hosted -and $wanted -eq $Hosted) {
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
    }
    else { Write-Warning 'Runner lookup failed; variable left unchanged.' }
    if ($Once) { return }
    Start-Sleep -Seconds $PollSeconds
}
