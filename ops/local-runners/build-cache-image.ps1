# Builds the runner image's download-cache layer from origin/main only.
#   pwsh -File build-cache-image.ps1 -Base mtl-local-runner:ubuntu-2404-6 -Tag mtl-local-runner:ubuntu-2404-7
param([Parameter(Mandatory)][string]$Base, [Parameter(Mandatory)][string]$Tag)
$ErrorActionPreference = 'Stop'
$repo = (git -C $PSScriptRoot rev-parse --show-toplevel)
git -C $repo fetch -q origin main
if ($LASTEXITCODE -ne 0) { throw 'Could not fetch origin/main.' }

$context = Join-Path ([IO.Path]::GetTempPath()) "mtl-cache-$([guid]::NewGuid().ToString('N'))"
$inputs = Join-Path $context 'inputs'
New-Item -ItemType Directory -Path $inputs | Out-Null
try {
    $archive = Join-Path $context 'main.tar'
    git -C $repo archive --output $archive origin/main requirements.lock requirements.txt `
        .github/test-requirements.txt .github/docs-requirements.txt apps/web/package.json apps/web/package-lock.json
    if ($LASTEXITCODE -ne 0) { throw 'git archive failed.' }
    Push-Location $inputs   # a relative path: GNU tar reads "C:" as a remote host
    try { tar -xf ../main.tar; if ($LASTEXITCODE -ne 0) { throw 'Could not unpack the inputs.' } }
    finally { Pop-Location }
    $pins = git -C $repo grep -h -o -E 'uses: [^ /]+/[^ /@]+(/[^ @]+)?@[0-9a-f]{40}' origin/main -- .github/workflows
    $actions = $pins | ForEach-Object {
        $name, $sha = ($_ -replace '^uses: ', '') -split '@'
        "$(($name -split '/')[0..1] -join '/') $sha"
    } | Sort-Object -Unique
    [IO.File]::WriteAllText((Join-Path $inputs 'actions.txt'), ($actions -join "`n") + "`n")
    # Inputs come from origin/main; the recipe is this checkout's Dockerfile.cache.
    $dockerfile = Join-Path $PSScriptRoot 'image/Dockerfile.cache'
    docker build --build-arg "BASE=$Base" -t $Tag -f $dockerfile $context
    if ($LASTEXITCODE -ne 0) { throw 'docker build failed.' }
}
finally { Remove-Item -Recurse -Force $context }
