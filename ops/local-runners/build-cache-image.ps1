# Builds the runner dependency layer (preinstalled locked packages, download caches and action
# archives) from origin/main only. The driver, recipe, lock files and action pins are all read
# from origin/main, and an existing tag is refused by the driver. Build under a new tag:
#   pwsh -File build-cache-image.ps1 -Base mtl-local-runner:ubuntu-2404-8 -Tag mtl-local-runner:ubuntu-2404-9
param(
    [Parameter(Mandatory)][string]$Base,
    [Parameter(Mandatory)][string]$Tag
)
$ErrorActionPreference = 'Stop'
$repo = (git -C $PSScriptRoot rev-parse --show-toplevel)
if ($LASTEXITCODE -ne 0) { throw 'Could not locate the repository root.' }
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
    & python $driver build --repo $repo --base $Base --tag $Tag
    if ($LASTEXITCODE -ne 0) { throw 'Runner image build failed.' }
}
finally { Remove-Item -Recurse -Force $context }
