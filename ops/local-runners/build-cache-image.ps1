# Builds the runner dependency layer (preinstalled locked packages, download caches and action
# archives) from origin/main only. A new tag is always required so existing tags stay intact.
#   pwsh -File build-cache-image.ps1 -Base mtl-local-runner:ubuntu-2404-8 -Tag mtl-local-runner:ubuntu-2404-9
# For a pre-merge test of a recipe change, pass the reviewed checkout recipe explicitly:
#   pwsh -File build-cache-image.ps1 -Base mtl-local-runner:ubuntu-2404-8 -Tag mtl-local-runner:test -Dockerfile ops/local-runners/image/Dockerfile.cache
param(
    [Parameter(Mandatory)][string]$Base,
    [Parameter(Mandatory)][string]$Tag,
    [string]$Dockerfile
)
$ErrorActionPreference = 'Stop'
$repo = (git -C $PSScriptRoot rev-parse --show-toplevel)
if ($LASTEXITCODE -ne 0) { throw 'Could not locate the repository root.' }
$arguments = @('-m', 'tools.ci.runner_image', 'build', '--repo', $repo, '--base', $Base, '--tag', $Tag)
if ($Dockerfile) { $arguments += @('--dockerfile', $Dockerfile) }
Push-Location $repo
try {
    & python @arguments
    if ($LASTEXITCODE -ne 0) { throw 'Runner image build failed.' }
}
finally { Pop-Location }
