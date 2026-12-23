# Flips the MJOBS_LINUX_RUNS_ON repository variable between the local mtl-local runners and
# GitHub-hosted. Uses the signed-in gh CLI; reads, stores and prints no token.
#   pwsh -File watchdog.ps1            run the loop
#   pwsh -File watchdog.ps1 -Once      one check
#   pwsh -File watchdog.ps1 -Install   start at every logon (scheduled task)
param([switch]$Once, [switch]$Install, [int]$PollSeconds = 60,
    [int]$MaxWaitMinutes = 10, [int]$HoldMinutes = 30)

$Repo = 'M-TechLabs/MJobs'
$Variable = 'MJOBS_LINUX_RUNS_ON'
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

# True when a job waiting for a local runner has been queued longer than MaxWaitMinutes.
function Test-LocalBacklog {
    $limit = [DateTimeOffset]::UtcNow.AddMinutes(-$MaxWaitMinutes)
    foreach ($status in 'queued', 'in_progress') {
        $runs = @(gh api "repos/$Repo/actions/workflows/ci.yml/runs?status=$status&per_page=50" --jq '.workflow_runs[].id')
        foreach ($run in $runs) {
            $waiting = @(gh api "repos/$Repo/actions/runs/$run/jobs?per_page=100" --jq '.jobs[] | select(.status == "queued" and any(.labels[]; . == "mtl-local")) | .created_at | fromdate')
            foreach ($created in $waiting) {
                if ([DateTimeOffset]::FromUnixTimeSeconds([long]$created) -lt $limit) { return $true }
            }
        }
    }
    return $false
}

$misses = 0
$holdUntil = [DateTimeOffset]::MinValue
$nextBacklogCheck = [DateTimeOffset]::MinValue
while ($true) {
    # One output line per online mtl-local runner, across every page.
    $names = @(gh api --paginate 'orgs/M-TechLabs/actions/runners?per_page=100' --jq '.runners[] | select(.status == "online" and any(.labels[]; .name == "mtl-local")) | .name')
    if ($LASTEXITCODE -eq 0) {
        $online = $names.Count
        if ([DateTimeOffset]::UtcNow -ge $nextBacklogCheck) {
            $nextBacklogCheck = [DateTimeOffset]::UtcNow.AddMinutes(3)
            if (Test-LocalBacklog) { $holdUntil = [DateTimeOffset]::UtcNow.AddMinutes($HoldMinutes) }
        }
        # Ephemeral runners re-register between jobs: fall back only after two empty checks.
        $misses = if ($online -gt 0) { 0 } else { $misses + 1 }
        $held = [DateTimeOffset]::UtcNow -lt $holdUntil
        $wanted = if ($held) { $Hosted } elseif ($misses -eq 0) { $Local } elseif ($misses -ge 2 -or $Once) { $Hosted } else { $null }
        if ($wanted) {
            $current = gh variable get $Variable --repo $Repo 2>$null
            if ($current -ne $wanted) {
                gh variable set $Variable --repo $Repo --body $wanted
                if ($LASTEXITCODE -eq 0) { Write-Host "$(Get-Date -Format o) online=$online -> $wanted" }
            }
        }
    }
    else { Write-Warning 'Runner lookup failed; variable left unchanged.' }
    if ($Once) { return }
    Start-Sleep -Seconds $PollSeconds
}
