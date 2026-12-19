#requires -Version 5.1
<#
.SYNOPSIS
Stores or removes the dedicated fine-grained runner PAT in Windows Credential Manager.

.DESCRIPTION
Prompts with a secure input box and writes a generic credential; the PAT is
never echoed, placed in process arguments, or written to disk. The dedicated
PAT should be scoped to MulattoTech/MJobs only with repository Administration
read/write (runner management) and no other permissions.
#>
param(
    [string]$CredentialTarget = 'mjobs-local-runner-pat',
    [string]$UserName = 'mjobs-local-runner',
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'

if (-not ('MjobsLocalRunnerCredWrite' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class MjobsLocalRunnerCredWrite {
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
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true, EntryPoint = "CredWriteW")]
    private static extern bool CredWriteW(ref CREDENTIAL credential, uint flags);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true, EntryPoint = "CredDeleteW")]
    private static extern bool CredDeleteW(string target, uint type, uint flags);
    public static void WriteGeneric(string target, string userName, string value) {
        byte[] bytes = System.Text.Encoding.Unicode.GetBytes(value);
        IntPtr blob = Marshal.AllocHGlobal(bytes.Length);
        try {
            Marshal.Copy(bytes, 0, blob, bytes.Length);
            CREDENTIAL cred = new CREDENTIAL();
            cred.Type = 1;
            cred.TargetName = target;
            cred.UserName = userName;
            cred.CredentialBlobSize = (uint)bytes.Length;
            cred.CredentialBlob = blob;
            cred.Persist = 2;
            if (!CredWriteW(ref cred, 0)) {
                throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error(),
                    "CredWriteW failed");
            }
        } finally {
            Marshal.FreeHGlobal(blob);
            Array.Clear(bytes, 0, bytes.Length);
        }
    }
    public static void DeleteGeneric(string target) {
        if (!CredDeleteW(target, 1, 0)) {
            int code = Marshal.GetLastWin32Error();
            if (code != 1168) {
                throw new System.ComponentModel.Win32Exception(code, "CredDeleteW failed");
            }
        }
    }
}
'@
}

if ($Remove) {
    [MjobsLocalRunnerCredWrite]::DeleteGeneric($CredentialTarget)
    Write-Output "Removed credential target: $CredentialTarget"
    exit 0
}

$secure = Read-Host -AsSecureString ("Enter fine-grained PAT for {0} (input hidden)" -f $CredentialTarget)
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    if ([string]::IsNullOrWhiteSpace($plain)) {
        throw 'PAT cannot be empty'
    }
    [MjobsLocalRunnerCredWrite]::WriteGeneric($CredentialTarget, $UserName, $plain.Trim())
} finally {
    if ($bstr -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
    $plain = $null
    $secure = $null
}
Write-Output "Stored credential target: $CredentialTarget"
