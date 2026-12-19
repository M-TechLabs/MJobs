#requires -Version 5.1
<#
.SYNOPSIS
Builds the pinned local runner image and writes image-build.json metadata.

.DESCRIPTION
Wrapper around build_runner_image.py. Default metadata path:
H:\MJobs-Local\runner\image-build.json. No container is started and nothing is
pushed. Owner: agents (MWorker/agents); Dylan approves changes.
#>
param(
    [string]$Tag = 'mjobs-ci-runner:local',
    [string]$Metadata = 'H:\MJobs-Local\runner\image-build.json',
    [switch]$NoBuild
)

$ErrorActionPreference = 'Stop'
$python = (Get-Command python -ErrorAction Stop).Source
$script = Join-Path $PSScriptRoot 'build_runner_image.py'
$arguments = @($script, '--tag', $Tag, '--metadata', $Metadata)
if ($NoBuild) { $arguments += '--no-build' }
& $python @arguments
exit $LASTEXITCODE
