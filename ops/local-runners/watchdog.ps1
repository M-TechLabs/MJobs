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

# Runs with a job that has waited for a local runner longer than MaxWaitMinutes.
function Get-StaleLocalRuns {
    $limit = [DateTimeOffset]::UtcNow.AddMinutes(-$MaxWaitMinutes)
    foreach ($status in 'queued', 'in_progress') {
        $runs = @(gh api "repos/$Repo/actions/workflows/ci.yml/runs?status=$status&per_page=50" --jq '.workflow_runs[] | "\(.id) \(.event)"')
        foreach ($run in $runs) {
            $id, $event = $run -split ' '
            $waiting = @(gh api "repos/$Repo/actions/runs/$id/jobs?per_page=100" --jq '.jobs[] | select(.status == "queued" and any(.labels[]; . == "mtl-local")) | .created_at | fromdate')
            if ($waiting | Where-Object { [DateTimeOffset]::FromUnixTimeSeconds([long]$_) -lt $limit }) {
                [pscustomobject]@{ Id = $id; Event = $event }
            }
        }
    }
}

# A queued job keeps its labels, but a re-run reads the variable again. Only pull request runs are
# re-run: cancelling a merge group run fails its required check and drops it from the queue.
function Restart-OnHosted($run) {
    gh run cancel $run.Id --repo $Repo
    foreach ($attempt in 1..30) {
        if ((gh run view $run.Id --repo $Repo --json status --jq .status) -eq 'completed') { break }
        Start-Sleep -Seconds 10
    }
    gh run rerun $run.Id --repo $Repo --failed
    Write-Host "$(Get-Date -Format o) re-ran stuck run $($run.Id) on hosted"
}

$misses = 0
$holdUntil = [DateTimeOffset]::MinValue
$stale = @()
$nextBacklogCheck = [DateTimeOffset]::MinValue
while ($true) {
    # One output line per online mtl-local runner, across every page.
    $names = @(gh api --paginate 'orgs/M-TechLabs/actions/runners?per_page=100' --jq '.runners[] | select(.status == "online" and any(.labels[]; .name == "mtl-local")) | .name')
    if ($LASTEXITCODE -eq 0) {
        $online = $names.Count
        if ([DateTimeOffset]::UtcNow -ge $nextBacklogCheck) {
            $nextBacklogCheck = [DateTimeOffset]::UtcNow.AddMinutes(3)
            $stale = @(Get-StaleLocalRuns)
            if ($stale) { $holdUntil = [DateTimeOffset]::UtcNow.AddMinutes($HoldMinutes) }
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
                $stale | Where-Object Event -eq 'pull_request' | ForEach-Object { Restart-OnHosted $_ }
                $stale = @()
            }
        }
    }
    else { Write-Warning 'Runner lookup failed; variable left unchanged.' }
    if ($Once) { return }
    Start-Sleep -Seconds $PollSeconds
}
