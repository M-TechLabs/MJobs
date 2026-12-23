# Flips the MJOBS_LINUX_RUNS_ON repository variable between the local mtl-local runners and
# GitHub-hosted. Uses the signed-in gh CLI; reads, stores and prints no token.
#   pwsh -File watchdog.ps1            run the loop
#   pwsh -File watchdog.ps1 -Once      one check
#   pwsh -File watchdog.ps1 -Install   start at every logon (scheduled task)
param([switch]$Once, [switch]$Install, [int]$PollSeconds = 60)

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

$misses = 0
while ($true) {
    # One output line per online mtl-local runner, across every page.
    # Both sizes must be online, or jobs for the missing size would queue.
    $labels = @(gh api --paginate 'orgs/M-TechLabs/actions/runners?per_page=100' --jq '.runners[] | select(.status == "online") | .labels[].name')
    if ($LASTEXITCODE -eq 0) {
        $online = [Math]::Min(@($labels -eq 'mtl-local').Count, @($labels -eq 'mtl-local-large').Count)
        # Ephemeral runners re-register between jobs: fall back only after two empty checks.
        $misses = if ($online -gt 0) { 0 } else { $misses + 1 }
        $wanted = if ($misses -eq 0) { $Local } elseif ($misses -ge 2 -or $Once) { $Hosted } else { $null }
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
