# Checks origin/main's lock files, action pins and recipe and builds a new numeric runner image
# tag when they changed, keeping the previous tags (nothing is deleted and no pool setting is
# touched). The driver itself is read from origin/main, not the current checkout. A new image
# only becomes active when the pools' image setting is changed separately.
#   pwsh -File ensure-runner-image.ps1 -Once          check and build once if needed
#   pwsh -File ensure-runner-image.ps1                check periodically in the foreground
#   pwsh -File ensure-runner-image.ps1 -Install       start at every logon (host change; ask first)
param(
    [switch]$Once,
    [switch]$Install,
    [string]$Base,
    [string]$Prefix = 'mtl-local-runner:ubuntu-2404-',
    [int]$PollSeconds = 1800
)
$ErrorActionPreference = 'Stop'
$repo = (git -C $PSScriptRoot rev-parse --show-toplevel)
if ($LASTEXITCODE -ne 0) { throw 'Could not locate the repository root.' }

function Invoke-RunnerImageCheck {
    git -C $repo fetch -q origin main
    if ($LASTEXITCODE -ne 0) { throw 'Could not fetch origin/main.' }
    $context = Join-Path ([IO.Path]::GetTempPath()) "mtl-runner-driver-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Path $context | Out-Null
    try {
        $archive = Join-Path $context 'driver.tar'
        git -C $repo archive --output $archive origin/main tools/ci/runner_image.py
        if ($LASTEXITCODE -ne 0) { throw 'Could not extract the origin/main runner image driver.' }
        Push-Location $context
        try {
            tar -xf driver.tar
            if ($LASTEXITCODE -ne 0) { throw 'Could not unpack the origin/main runner image driver.' }
        }
        finally { Pop-Location }
        $driver = Join-Path $context 'tools/ci/runner_image.py'
        $arguments = @('ensure', '--repo', $repo, '--prefix', $Prefix)
        if ($Base) { $arguments += @('--base', $Base) }
        & python $driver @arguments
        if ($LASTEXITCODE -ne 0) { throw 'Runner image check or build failed.' }
    }
    finally { Remove-Item -Recurse -Force $context }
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
