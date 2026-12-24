# Checks origin/main's lock files and action pins and builds a new numeric runner image tag when
# they changed, keeping the previous tags (nothing is deleted and no pool setting is touched).
# A new image only becomes active when the pools' image setting is changed separately.
#   pwsh -File ensure-runner-image.ps1 -Once          check and build once if needed
#   pwsh -File ensure-runner-image.ps1                check periodically in the foreground
#   pwsh -File ensure-runner-image.ps1 -Install       start at every logon (host change; ask first)
param(
    [switch]$Once,
    [switch]$Install,
    [string]$Base,
    [string]$Ref = 'origin/main',
    [string]$Prefix = 'mtl-local-runner:ubuntu-2404-',
    [int]$PollSeconds = 1800
)
$ErrorActionPreference = 'Stop'
$repo = (git -C $PSScriptRoot rev-parse --show-toplevel)
if ($LASTEXITCODE -ne 0) { throw 'Could not locate the repository root.' }
$arguments = @('-m', 'tools.ci.runner_image', 'ensure', '--repo', $repo,
               '--ref', $Ref, '--prefix', $Prefix)
if ($Base) { $arguments += @('--base', $Base) }

function Invoke-RunnerImageCheck {
    Push-Location $repo
    try {
        & python @arguments
        if ($LASTEXITCODE -ne 0) { throw 'Runner image check or build failed.' }
    }
    finally { Pop-Location }
}

if ($Install) {
    $action = New-ScheduledTaskAction -Execute (Get-Command pwsh).Source -Argument (
        "-NoProfile -WindowStyle Hidden -File `"$PSCommandPath`" -PollSeconds $PollSeconds")
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName 'MTL local runner image rebuild' -Action $action `
        -Trigger $trigger -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName 'MTL local runner image rebuild'
    return
}

if ($Once) {
    Invoke-RunnerImageCheck
    return
}

while ($true) {
    Invoke-RunnerImageCheck
    Start-Sleep -Seconds $PollSeconds
}
