[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$RepositoryRoot,
    [Parameter(Mandatory = $true)][string]$RuntimeBundle,
    [Parameter(Mandatory = $true)][ValidatePattern('^[0-9a-f]{64}$')][string]$ExpectedRuntimeManifestSha256
)

$ErrorActionPreference = 'Stop'
$SourceCommit = 'f8c2e4b12e107ba9a4014d15cc0355062a076f60'
$Git = 'C:\Program Files\Git\cmd\git.exe'
$Docker = 'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
$Gh = 'C:\Program Files\GitHub CLI\gh.exe'
$OrgRoot = 'C:\Program Files\M-TechLabs'
$MJobsRoot = Join-Path $OrgRoot 'MJobs'
$Parent = Join-Path $MJobsRoot 'B1Pilot'
$Install = Join-Path $Parent 'sealed'
$AdminSid = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$SystemSid = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$ExpectedPublishers = @{
    'git' = 'CN=Johannes Schindelin'
    'docker' = 'CN=Docker Inc'
    'gh' = 'CN="GitHub, Inc."'
}

function Assert-Administrator {
    $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [System.Security.Principal.WindowsPrincipal]::new($identity)
    if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this installer from an elevated Administrator PowerShell.'
    }
}

function Assert-PlainPath([string]$Path) {
    $resolved = [IO.Path]::GetFullPath($Path)
    $current = $resolved
    while ($current) {
        if (Test-Path -LiteralPath $current) {
            $item = Get-Item -LiteralPath $current -Force
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
                throw "Reparse point refused: $current"
            }
        }
        $next = Split-Path -Parent $current
        if (-not $next -or $next -eq $current) { break }
        $current = $next
    }
    return $resolved
}

function Set-AdminAcl([string]$Path, [bool]$Directory) {
    $acl = if ($Directory) {
        New-Object System.Security.AccessControl.DirectorySecurity
    } else {
        New-Object System.Security.AccessControl.FileSecurity
    }
    $acl.SetAccessRuleProtection($true, $false)
    $acl.SetOwner($AdminSid)
    $inherit = if ($Directory) {
        [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor
            [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
    } else { [System.Security.AccessControl.InheritanceFlags]::None }
    foreach ($sid in @($SystemSid, $AdminSid)) {
        $rule = [System.Security.AccessControl.FileSystemAccessRule]::new(
            $sid, [System.Security.AccessControl.FileSystemRights]::FullControl,
            $inherit, [System.Security.AccessControl.PropagationFlags]::None,
            [System.Security.AccessControl.AccessControlType]::Allow)
        [void]$acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Start-GitArchive([string]$Repo, [string]$Commit, [string]$Output) {
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $Git
    $start.Arguments = '-C "' + $Repo + '" archive --format=zip --output="' + $Output + '" ' + $Commit
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.EnvironmentVariables.Clear()
    $start.EnvironmentVariables['SYSTEMROOT'] = 'C:\Windows'
    $start.EnvironmentVariables['WINDIR'] = 'C:\Windows'
    $start.EnvironmentVariables['PATH'] = 'C:\Windows\System32;C:\Program Files\Git\cmd'
    $start.EnvironmentVariables['GIT_CONFIG_NOSYSTEM'] = '1'
    $start.EnvironmentVariables['GIT_CONFIG_GLOBAL'] = 'NUL'
    $start.EnvironmentVariables['GIT_NO_REPLACE_OBJECTS'] = '1'
    $process = [System.Diagnostics.Process]::Start($start)
    if (-not $process.WaitForExit(30000)) {
        $process.Kill()
        throw 'Git archive timed out.'
    }
    if ($process.ExitCode -ne 0) { throw 'Git archive failed.' }
}

function Get-ExactHead([string]$Repo) {
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = $Git
    $start.Arguments = '-C "' + $Repo + '" rev-parse --verify "HEAD^{commit}"'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.EnvironmentVariables.Clear()
    $start.EnvironmentVariables['SYSTEMROOT'] = 'C:\Windows'
    $start.EnvironmentVariables['WINDIR'] = 'C:\Windows'
    $start.EnvironmentVariables['PATH'] = 'C:\Windows\System32;C:\Program Files\Git\cmd'
    $start.EnvironmentVariables['GIT_CONFIG_NOSYSTEM'] = '1'
    $start.EnvironmentVariables['GIT_CONFIG_GLOBAL'] = 'NUL'
    $start.EnvironmentVariables['GIT_NO_REPLACE_OBJECTS'] = '1'
    $process = [System.Diagnostics.Process]::Start($start)
    $output = $process.StandardOutput.ReadToEnd()
    $null = $process.StandardError.ReadToEnd()
    if (-not $process.WaitForExit(30000) -or $process.ExitCode -ne 0) { throw 'Git exact-head verification failed.' }
    return $output.Trim()
}

Assert-Administrator
if ($SourceCommit -notmatch '^[0-9a-f]{40}$') { throw 'Installer source commit pin is not finalized.' }
$null = Assert-PlainPath $OrgRoot
$null = Assert-PlainPath $MJobsRoot
New-Item -ItemType Directory -Path $OrgRoot, $MJobsRoot -Force | Out-Null
Set-AdminAcl $OrgRoot $true
Set-AdminAcl $MJobsRoot $true
$repo = Assert-PlainPath $RepositoryRoot
$bundle = Assert-PlainPath $RuntimeBundle
foreach ($path in @($Git, $Docker, $Gh)) {
    $null = Assert-PlainPath $path
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw "Required absolute executable missing: $path" }
    $signature = Get-AuthenticodeSignature -LiteralPath $path
    if ($signature.Status -ne 'Valid') {
        throw "Executable signature verification failed: $path"
    }
    $name = if ($path -eq $Git) { 'git' } elseif ($path -eq $Docker) { 'docker' } else { 'gh' }
    if (-not $signature.SignerCertificate.Subject.StartsWith($ExpectedPublishers[$name], [StringComparison]::OrdinalIgnoreCase)) {
        throw "Executable publisher refused: $path"
    }
}
if (Test-Path -LiteralPath $Install) { throw 'Sealed install already exists; refusing replacement.' }
if (-not (Test-Path -LiteralPath (Join-Path $bundle 'bundle-manifest.json') -PathType Leaf)) {
    throw 'Runtime bundle manifest is missing.'
}
$manifestPath = Join-Path $bundle 'bundle-manifest.json'
if ((Get-Item -LiteralPath $manifestPath).Length -gt 1048576) { throw 'Runtime manifest too large.' }
if ((Get-FileHash -LiteralPath $manifestPath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $ExpectedRuntimeManifestSha256) {
    throw 'Runtime bundle manifest hash does not match the owner supplied trusted pin.'
}
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
if ($manifest.schema_version -ne 1 -or -not ($manifest.files -is [array]) -or $manifest.files.Count -lt 1) {
    throw 'Runtime manifest schema refused.'
}

$head = Get-ExactHead $repo
if ($head -ne $SourceCommit) { throw 'Repository is not at the exact pinned source commit.' }
$temp = Join-Path $MJobsRoot ('.mjobs-b1-sealed-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temp | Out-Null
Set-AdminAcl $temp $true
try {
    $archive = Join-Path $temp 'source.zip'
    Start-GitArchive $repo $SourceCommit $archive
    $stage = Join-Path $temp 'install'
    New-Item -ItemType Directory -Path $stage | Out-Null
    $app = Join-Path $stage 'app'
    $python = Join-Path $stage 'python'
    New-Item -ItemType Directory -Path $app, $python | Out-Null
    Expand-Archive -LiteralPath $archive -DestinationPath $app
    $null = Assert-PlainPath $app

    $seen = @{}
    foreach ($entry in $manifest.files) {
        if ($entry.path -isnot [string] -or $entry.sha256 -notmatch '^[0-9a-f]{64}$') { throw 'Runtime file record malformed.' }
        $relative = $entry.path.Replace('/', '\')
        if ([IO.Path]::IsPathRooted($relative) -or $relative.Contains(':') -or
            $relative.Split('\') -contains '..' -or $relative.Split('\') -contains '.' -or
            $relative.Split('\') -contains '' -or $seen.ContainsKey($relative)) {
            throw 'Runtime file path refused.'
        }
        $seen[$relative] = $true
        $source = Assert-PlainPath (Join-Path $bundle $relative)
        if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw 'Runtime file missing.' }
        if ((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash.ToLowerInvariant() -ne $entry.sha256) {
            throw "Runtime file hash mismatch: $relative"
        }
        $destination = Join-Path $python $relative
        $destinationParent = Split-Path -Parent $destination
        New-Item -ItemType Directory -Force -Path $destinationParent | Out-Null
        Copy-Item -LiteralPath $source -Destination $destination
        if ((Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash.ToLowerInvariant() -ne $entry.sha256) {
            throw "Runtime file changed while being copied: $relative"
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $python 'python.exe') -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $python 'python._pth') -PathType Leaf)) {
        throw 'Runtime bundle must include python.exe and python._pth.'
    }
    $expectedPth = @('python312.zip', '.', 'Lib\site-packages', '..\app')
    $actualPth = @(Get-Content -LiteralPath (Join-Path $python 'python._pth'))
    if ($actualPth.Count -ne $expectedPth.Count) { throw 'Python isolated path file has unexpected entries.' }
    for ($index = 0; $index -lt $expectedPth.Count; $index++) {
        if ($actualPth[$index].Trim() -cne $expectedPth[$index]) { throw 'Python isolated path file refused.' }
    }
    foreach ($required in @('python312.zip', 'python312.dll', 'python3.dll',
                            'Lib\site-packages\psutil\__init__.py',
                            'Lib\site-packages\psutil\_psutil_windows.pyd')) {
        if (-not (Test-Path -LiteralPath (Join-Path $python $required) -PathType Leaf)) {
            throw "Required pinned runtime/package file missing: $required"
        }
    }

    foreach ($directory in @($OrgRoot, $MJobsRoot, $Parent)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
        Set-AdminAcl $directory $true
    }
    New-Item -ItemType Directory -Path $Install | Out-Null
    Set-AdminAcl $Install $true
    Get-ChildItem -LiteralPath $stage -Force | Move-Item -Destination $Install
    foreach ($directory in Get-ChildItem -LiteralPath $Install -Directory -Recurse -Force) {
        Set-AdminAcl $directory.FullName $true
    }
    foreach ($file in Get-ChildItem -LiteralPath $Install -File -Recurse -Force) {
        Set-AdminAcl $file.FullName $false
    }
    foreach ($leaf in @('consumed', 'gh-config', 'docker-config')) {
        $directory = Join-Path $Install $leaf
        New-Item -ItemType Directory -Path $directory | Out-Null
        Set-AdminAcl $directory $true
    }

    $toolHashes = [ordered]@{}
    foreach ($pair in @(@('git', $Git), @('docker', $Docker), @('gh', $Gh))) {
        $toolHashes[$pair[0]] = (Get-FileHash -LiteralPath $pair[1] -Algorithm SHA256).Hash.ToLowerInvariant()
    }
    $toolFile = Join-Path $Install 'tool-hashes.json'
    [IO.File]::WriteAllText($toolFile, ($toolHashes | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
    Set-AdminAcl $toolFile $false
    $record = [ordered]@{ schema_version = 1; source_commit = $SourceCommit; runtime_manifest_sha256 = $ExpectedRuntimeManifestSha256 }
    [IO.File]::WriteAllText((Join-Path $Install 'install-record.json'), ($record | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
    Set-AdminAcl (Join-Path $Install 'install-record.json') $false
    Set-AdminAcl $Install $true
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Recurse -Force }
}

$launcher = @'
param([Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$RunId)
$ErrorActionPreference = 'Stop'
$systemRoot = 'C:\Windows'
Get-ChildItem Env: | ForEach-Object { Remove-Item -LiteralPath ('Env:' + $_.Name) }
$env:SystemRoot = $systemRoot
$env:WINDIR = $systemRoot
$env:PATH = "$systemRoot\System32;C:\Program Files\Git\cmd;C:\Program Files\Docker\Docker\resources\bin;C:\Program Files\GitHub CLI"
$env:DOCKER_CONFIG = Join-Path $PSScriptRoot 'docker-config'
Set-Location -LiteralPath $PSScriptRoot
& (Join-Path $PSScriptRoot 'python\python.exe') -I -m tools.local_runner.pilot_entrypoint --run-id $RunId
exit $LASTEXITCODE
'@
[IO.File]::WriteAllText((Join-Path $Install 'run-b1-pilot.ps1'), $launcher, [Text.UTF8Encoding]::new($false))
Set-AdminAcl (Join-Path $Install 'run-b1-pilot.ps1') $false
Write-Output "Sealed B1 install created at $Install for $SourceCommit."
