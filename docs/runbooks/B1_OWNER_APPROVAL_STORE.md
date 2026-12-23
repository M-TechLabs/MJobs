# B1 owner approval store

The loader accepts one `approval.json` under
`C:\Program Files\M-TechLabs\MJobs\B1Pilot\sealed`.
Its object is `{"approval_receipt":{...},"approval":{"kind":"b1-pilot-window-approval","receipt_sha256":"<sha256 of canonical approval_receipt>"}}`.
It checks Windows token elevation, the fixed directory chain, owner and write
ACEs on each directory and file, rejects reparse points, then atomically renames
the approval into `consumed/<sha256-of-file>.consumed` with write-through before
the supervisor proceeds. A malformed or mismatched approval is also burned.

From an elevated Administrator PowerShell, the owner can provision the store
with these commands (they were not run while preparing this change):

```powershell
$base = 'C:\Program Files\M-TechLabs\MJobs\B1Pilot'
$root = Join-Path $base 'sealed'
$consumed = Join-Path $root 'consumed'
New-Item -ItemType Directory -Force -Path $consumed | Out-Null
foreach ($path in @($base, $root, $consumed)) {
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
```

Write the reviewed JSON approval to
`C:\Program Files\M-TechLabs\MJobs\B1Pilot\sealed\approval.json` and set its
owner to Administrators with only SYSTEM and Administrators granted write
access. Do not run the pilot from this agent-writable checkout. See
[B1 sealed owner installation](B1_SEALED_INSTALL.md) for the installer
verification and single launch command.

An in-process elevation check cannot prevent elevated Python code from calling
Docker or `gh` directly. It also cannot make writable repository code, Python
packages, PATH entries, or Docker/gh configuration trustworthy. Running this
worktree elevated would execute code an agent can change as Administrator and
defeat the approval boundary. A protected reviewed installation and trusted
runtime/configuration are still required before any owner launch is safe.
