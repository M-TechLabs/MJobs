# B1 sealed owner installation

The production `run_approved_window` API takes only `Documents` and `run_id`;
it chooses the Windows approval loader, elevation check, adapters, config paths,
and source pin internally. The supported process command is generated at
`C:\Program Files\M-TechLabs\MJobs\B1Pilot\sealed\run-b1-pilot.ps1`; it clears inherited
environment variables, sets a small fixed PATH, then launches the installed
interpreter with `-I -m tools.local_runner.pilot_entrypoint`. The interpreter's
`python._pth` is part of the hash-pinned runtime bundle and must list only the
installed runtime, its packages, and the sealed app directory.

## Verify the installer before any elevated execution

The installer script may be in an agent-writable checkout. Obtain the expected
installer SHA-256 and source commit from the coordinator's reviewed exact-head
handoff through a trusted channel. Copy the script into the existing
Administrator/SYSTEM-only parent, compare the copied file's hash, and execute
only that protected copy. These commands are examples; replace the two quoted
pins with the coordinator's exact reviewed values.

### Step 1: create the source checkout (before the installer)

The installer's `-RepositoryRoot` must be a detached checkout at exactly the
pinned `$SourceCommit` (`caa4be09822583b5a6f6858a31d65e4afd80b50c`). Create it
first, then verify it, then run the installer snippet below:

```powershell
New-Item -ItemType Directory -Force -Path 'H:\DEV\MJobs-install-src' | Out-Null
git -C 'H:\DEV\MJobs-worktrees\b1-activation-gates' worktree add --detach 'H:\DEV\MJobs-install-src\caa4be098' caa4be09822583b5a6f6858a31d65e4afd80b50c
git -C 'H:\DEV\MJobs-install-src\caa4be098' rev-parse HEAD   # must print caa4be09822583b5a6f6858a31d65e4afd80b50c
```

An existing empty directory is accepted by `git worktree add`. Do not reuse a
directory that already holds another checkout.

### Step 2: installer invocation

```powershell
$org = 'C:\Program Files\M-TechLabs'
$mjobs = Join-Path $org 'MJobs'
foreach ($path in @($org, $mjobs)) {
  New-Item -ItemType Directory -Force -Path $path | Out-Null
  $acl = New-Object System.Security.AccessControl.DirectorySecurity
  $acl.SetAccessRuleProtection($true, $false)
  $acl.SetOwner([System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))
  foreach ($sid in @('S-1-5-18', 'S-1-5-32-544')) {
    $identity = [System.Security.Principal.SecurityIdentifier]::new($sid)
    $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($identity, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    [void]$acl.AddAccessRule($rule)
  }
  Set-Acl -LiteralPath $path -AclObject $acl
}
$source = 'H:\DEV\MJobs-worktrees\b1-activation-gates\tools\local_runner\install_b1_sealed.ps1'
$protectedCopy = 'C:\Program Files\M-TechLabs\MJobs\install_b1_sealed.ps1'
$expectedScriptSha256 = '<reviewed installer SHA-256>'
Copy-Item -LiteralPath $source -Destination $protectedCopy
if ((Get-FileHash -LiteralPath $protectedCopy -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedScriptSha256) { throw 'Installer hash mismatch' }
$runtimeBundle = 'D:\OwnerVerified\PythonRuntimeBundle'
$expectedRuntimeManifestSha256 = '<independently verified bundle-manifest SHA-256>'
& $protectedCopy -RepositoryRoot 'H:\DEV\MJobs-install-src\caa4be098' -RuntimeBundle $runtimeBundle -ExpectedRuntimeManifestSha256 $expectedRuntimeManifestSha256
```

### Two checkouts: script and source

The script and the source are separate paths. The script checkout is any
checkout whose `tools/local_runner/install_b1_sealed.ps1` is the reviewed copy;
its hash is checked after copying to the protected path. The source checkout is
the detached worktree from Step 1, used only as `-RepositoryRoot`.

The pin commit that carries the reviewed script is a descendant of the source
commit and is not itself installable: the installer refuses any HEAD other than
the pinned commit. Do not point `-RepositoryRoot` at the script checkout.

Before running it, the owner must obtain a runtime bundle whose manifest digest
is independently pinned from the runtime/package source. The manifest lists
every relative file path and its SHA-256; the bundle must include `python.exe`,
`python._pth`, Python DLLs/stdlib, and `psutil` (used for host capacity). The
installer hashes and parses one locked open manifest snapshot, copies each
runtime file into an admin-only staging directory, and verifies the copied
bytes there before installation. It archives one embedded
source commit with the absolute Git executable, requires valid Authenticode on
the absolute Git, Docker CLI, and `gh` executables, then records their hashes in
the admin-only install. It refuses replacement of an existing sealed install.
The pinned bundle digest is an explicit owner input because no trusted runtime
bundle or package lock is present in this repository. Do not choose a digest
from the agent-writable bundle itself.

The script source pin is finalized in its own follow-up commit after the sealed
implementation commit; until that pin and runtime digest are shown in the
coordinator handoff, the installer deliberately refuses to run. The installer
contains ACL changes for the owner's later run; none were executed during this
task.
The OS-owned `C:\Program Files` ancestor remains writable by Windows
TrustedInstaller for servicing; the loader allows that principal only on this
fixed parent. The newly created `M-TechLabs\MJobs\B1Pilot\sealed` tree itself
permits writes only to Administrators and SYSTEM. Windows servicing and an
administrator who can take ownership remain outside this boundary. Git,
Docker, and `gh` are hash-checked from protected manifest values, then launched
by their fixed Program Files paths; an administrator or vendor updater could
replace a binary between signature verification and hash capture at install,
or between runtime hash check and `CreateProcess`. This agent-writable user
boundary excludes such administrators/updaters, so their replacement race is
an explicit residual.

## Owner files and launch

Place `documents.json`, `approval.json`, `gh-config`, and `docker-config` below
`C:\Program Files\M-TechLabs\MJobs\B1Pilot\sealed` using an elevated owner session. Keep
all files and directory ACLs limited to Administrators and SYSTEM. `documents.json`
contains base64 receipt fields and the four approval objects described by the
entrypoint schema. `approval.json` uses the schema in
[B1 owner approval store](B1_OWNER_APPROVAL_STORE.md); consumption moves it
atomically into the protected `consumed` directory. `gh-config` and
`docker-config` must be owner-curated copies with protected ACLs.

After reviewing the install record and confirming the exact requested run ID,
the single launch command is:

```powershell
& 'C:\Program Files\M-TechLabs\MJobs\B1Pilot\sealed\run-b1-pilot.ps1' -RunId 123456789
```

Do not run that command from an agent-writable checkout. The setup still cannot
seal Docker Desktop's service, daemon, VM, network settings, image store, or
host policy; the local hash check covers the Docker CLI executable only. An
elevated Python process can also make direct network or Docker API calls, so the
in-process gate is not a sandbox for the installed Python code. Keep the exact
reviewed application/runtime bytes and owner-managed configuration protected.
