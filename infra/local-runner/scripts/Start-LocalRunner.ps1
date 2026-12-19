#requires -Version 5.1
<#
.SYNOPSIS
Starts the foreground MJobs local runner supervisor (no service/autostart).

.DESCRIPTION
The PAT is read from Windows Credential Manager (generic target
"mjobs-local-runner-pat") and piped to the Python supervisor on stdin. It is
never placed in process arguments, environment files, or logs. Use
-UseEnvironment only when a dedicated MJOBS_LOCAL_RUNNER_PAT is already set in
the operator's environment.
#>
param(
    [ValidateSet(1, 2)]
    [int]$Slots = 1,
    [ValidateSet('stage1_single', 'stage1_dual', '')]
    [string]$Profile = '',
    [string]$Image = '',
    [string]$CredentialTarget = 'mjobs-local-runner-pat',
    [string]$LogFile = 'H:\MJobs-Local\runner\logs\launcher.log',
    [switch]$UseEnvironment
)

$ErrorActionPreference = 'Stop'

if (-not ('MjobsLocalRunnerCred' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class MjobsLocalRunnerCred {
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct FILETIME { public uint Low; public uint High; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct CREDENTIAL {
        public uint Flags;
        public uint Type;
        public string TargetName;
        public string Comment;
        public FILETIME LastWritten;
        public uint CredentialBlobSize;
        public IntPtr CredentialBlob;
        public uint Persist;
        public uint AttributeCount;
        public IntPtr Attributes;
        public string TargetAlias;
        public string UserName;
    }
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true, EntryPoint = "CredReadW")]
    private static extern bool CredReadW(string target, uint type, uint flags, out IntPtr credential);
    [DllImport("advapi32.dll", SetLastError = true)]
    private static extern void CredFree(IntPtr buffer);
    public static string ReadGeneric(string target) {
        IntPtr ptr;
        if (!CredReadW(target, 1, 0, out ptr)) {
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(),
                "Credential Manager target not found: " + target);
        }
        try {
            CREDENTIAL cred = (CREDENTIAL)Marshal.PtrToStructure(ptr, typeof(CREDENTIAL));
            if (cred.CredentialBlob == IntPtr.Zero || cred.CredentialBlobSize == 0) return "";
            byte[] bytes = new byte[cred.CredentialBlobSize];
            Marshal.Copy(cred.CredentialBlob, bytes, 0, bytes.Length);
            string value = Encoding.Unicode.GetString(bytes).TrimEnd('\0', '\r', '\n', ' ');
            Array.Clear(bytes, 0, bytes.Length);
            return value;
        } finally {
            CredFree(ptr);
        }
    }
}
'@
}

$python = (Get-Command python -ErrorAction Stop).Source
$supervisor = Join-Path $PSScriptRoot 'runner_supervisor.py'
if (-not (Test-Path -LiteralPath $supervisor -PathType Leaf)) {
    throw "Supervisor script not found: $supervisor"
}
$arguments = @($supervisor, '--log-file', $LogFile)
if ($PSBoundParameters.ContainsKey('Slots')) {
    $arguments += @('--slots', "$Slots")
}
if ($Profile) { $arguments += @('--profile', $Profile) }
if ($Image) { $arguments += @('--image', $Image) }

if ($UseEnvironment) {
    $arguments += @('--pat-source', 'env')
    & $python @arguments
    exit $LASTEXITCODE
}

$arguments += @('--pat-source', 'stdin')
$secret = $null
try {
    $secret = [MjobsLocalRunnerCred]::ReadGeneric($CredentialTarget)
    if ([string]::IsNullOrWhiteSpace($secret)) {
        throw "Credential Manager target $CredentialTarget is empty"
    }
    $quoted = ($arguments | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $python
    $info.Arguments = $quoted
    $info.UseShellExecute = $false
    $info.RedirectStandardInput = $true
    $process = [System.Diagnostics.Process]::Start($info)
    $process.StandardInput.Write($secret)
    $process.StandardInput.Write("`n")
    $process.StandardInput.Close()
    $process.WaitForExit()
    exit $process.ExitCode
} finally {
    if ($null -ne $secret) {
        $secret = $null
    }
}
