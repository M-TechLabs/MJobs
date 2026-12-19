# Per-user, explicit opt-in / owned opt-out for starting the MJobs manual launcher at sign-in.
# Writes or removes exactly one owned entry in the Windows Startup folder. Never edits the
# launcher, the registry, scheduled tasks, or services, and never starts a process (the optional -IncludeWatchdog
# only adds a second line to the owned entry that runs at sign-in; nothing runs during OptIn).
#
# Ownership is proven by a persisted record, not by the marker text alone. The record lives in a
# private per-user state folder outside Startup (-StateRoot). It binds the canonical checkout, the
# entry name, the expected payload hash, and the object identity (64-bit volume serial plus 128-bit
# file ID from FILE_ID_INFO) of the exact object.
# A copied marker has a different identity and is never adopted or removed.
#
# Mutation rules (every mutation is bound to a held handle, never to a pathname):
# - Records are generation files (ownership-NNNNNNNNNN.json). Each write creates a new file exclusively
#   (CREATE_NEW) WITHOUT delete-on-close, writes and flushes it, and only then supersedes older generations.
# - Install, update and removal are two-phase: a pending record is written before the Startup object
#   changes, and a committed record is written after. Recovery resolves each pending state by comparing the
#   record with the identity and hash of the object actually held, and fails closed on any other combination.
# - Objects are claimed with no-follow handles (FILE_SHARE_READ only). Renames are by handle with
#   ReplaceIfExists = FALSE. Deletion is by handle (FileDispositionInfo) and only for a positively owned object:
#   one this process created and still holds, or one whose identity and payload hash match a record.
#
# Explicit limits:
# - At most one stage object (<EntryName>.stage) and one retired object (<EntryName>.retired) exist per entry
#   in the state folder. Creating either fails closed if its name is already occupied.
# - No object is created with delete-on-close. A crash can therefore leave one unreferenced stage, one
#   unreferenced retired object, or one partial generation file. A later run never deletes an object it
#   cannot positively attribute: it fails closed and reports the name. Unverifiable generation files are
#   counted and capped at MaxInvalidRecords, after which the state fails closed.
# - Each generation file carries its own number and entry name, and is trusted only if it matches both.
#   No cross-generation chain is stored; a valid superseded generation is removed only after its successor
#   is complete.
# - Each record and each object read is capped at 64 KiB.
[CmdletBinding()]
param(
  [Parameter(Mandatory)][ValidateSet('Status','OptIn','OptOut')][string]$Action,
  # Omitted: the Windows known Startup folder (honours folder redirection). Tests must pass a temp folder.
  [string]$StartupRoot,
  # Private per-user ownership state, outside Startup. Omitted: LocalAppData\MJobs\startup-ownership.
  [string]$StateRoot,
  # Must be the canonical checkout (a real .git directory); linked worktrees are refused.
  [string]$RepoRoot,
  [string]$EntryName='MJobs-Mission-Control-Startup.cmd',
  # Test seam only: forces the entry lookup to fail with an access-class error.
  [switch]$InjectLookupFault,
  # Optional, default OFF. OptIn only: also starts the per-user desktop watchdog (tools.maintenance.desktop_watchdog)
  # after the launcher. User session only, no elevation. Toggling it re-registers the entry like any payload change.
  [switch]$IncludeWatchdog,
  # Python for the watchdog. Omitted: the first python on PATH, resolved once at OptIn and written as an absolute path.
  [string]$WatchdogPython,
  [ValidatePattern('^[a-z][a-z0-9-]{0,39}$')][string]$WatchdogProject='mjobs',
  [ValidateRange(1024,65535)][int]$WatchdogPort=18700
)
$ErrorActionPreference='Stop'
$Marker='MJOBS-USER-STARTUP-397'
$OwnedLine="REM $Marker owned entry; remove with Set-MJobsUserStartup.ps1 -Action OptOut"
$Ascii=[Text.Encoding]::ASCII
$MaxObjectBytes=65536
$MaxRecordBytes=65536
$MaxInvalidRecords=4

if(-not $RepoRoot){$RepoRoot=$PSScriptRoot}
$RepoRoot=[IO.Path]::GetFullPath($RepoRoot)
if(-not $StartupRoot){
  $StartupRoot=[Environment]::GetFolderPath('Startup')
  if([string]::IsNullOrEmpty($StartupRoot)){throw 'The user Startup folder could not be resolved'}
}
$StartupRoot=[IO.Path]::GetFullPath($StartupRoot)
if(-not $StateRoot){
  $StateRoot=Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'MJobs\startup-ownership'
}
$StateRoot=[IO.Path]::GetFullPath($StateRoot)

if($EntryName -ne [IO.Path]::GetFileName($EntryName) -or
   $EntryName.IndexOfAny([IO.Path]::GetInvalidFileNameChars()) -ge 0 -or
   -not $EntryName.EndsWith('.cmd')){
  throw 'Invalid entry name'
}
$entry=Join-Path $StartupRoot $EntryName
$launcher=Join-Path $RepoRoot 'Start-MJobs.ps1'
$psExe=Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
# One fixed stage and one fixed retired name per entry: their creation is exclusive, so they never accumulate.
$StageName="$EntryName.stage"
$RetiredName="$EntryName.retired"
$StagePath=Join-Path $StateRoot $StageName
$RetiredPath=Join-Path $StateRoot $RetiredName

# Handle-bound Win32 surface: CreateFileW, ReadFile, WriteFile, FlushFileBuffers,
# SetFileInformationByHandle and GetFileInformationByHandleEx (FileIdInfo). No pathname delete, move or overwrite.
$NativeSource=@'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class MJobsStartupNative
{
    const uint GENERIC_READ = 0x80000000;
    const uint GENERIC_WRITE = 0x40000000;
    const uint DELETE = 0x00010000;
    const uint FILE_SHARE_READ = 0x00000001;
    const uint OPEN_EXISTING = 3;
    const uint CREATE_NEW = 1;
    const uint FILE_ATTRIBUTE_NORMAL = 0x00000080;
    const uint FILE_READ_ATTRIBUTES = 0x00000080;
    const uint FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000;
    const int FileRenameInfo = 3;
    const int FileDispositionInfo = 4;
    const int FileIdInfo = 18;

    // FILE_ID_INFO (winbase.h): 64-bit volume serial number and 128-bit file identifier.
    // Field widths and offsets match the native layout exactly (24 bytes, 8-byte aligned).
    // The older by-handle information structure is not used: its FILETIME fields must be laid out as
    // 32-bit pairs, and its 64-bit index is not a unique identity on every filesystem.
    [StructLayout(LayoutKind.Sequential)]
    struct FILE_ID_INFO
    {
        public ulong VolumeSerialNumber;
        [MarshalAs(UnmanagedType.ByValArray, SizeConst = 16)]
        public byte[] FileId;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFileW(string lpFileName, uint dwDesiredAccess, uint dwShareMode,
        IntPtr lpSecurityAttributes, uint dwCreationDisposition, uint dwFlagsAndAttributes, IntPtr hTemplateFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool ReadFile(SafeFileHandle hFile, byte[] lpBuffer, uint nNumberOfBytesToRead,
        out uint lpNumberOfBytesRead, IntPtr lpOverlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool WriteFile(SafeFileHandle hFile, byte[] lpBuffer, uint nNumberOfBytesToWrite,
        out uint lpNumberOfBytesWritten, IntPtr lpOverlapped);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool FlushFileBuffers(SafeFileHandle hFile);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetFileInformationByHandle(SafeFileHandle hFile, int FileInformationClass,
        byte[] lpFileInformation, uint dwBufferSize);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileInformationByHandleEx(SafeFileHandle hFile, int FileInformationClass,
        out FILE_ID_INFO info, uint dwBufferSize);

    // Claims an existing object with a no-follow handle. Returns null only when the name does not exist.
    // FILE_SHARE_READ only: no other handle may write, rename or delete the object while this one is open.
    public static SafeFileHandle OpenObject(string path, bool delete)
    {
        uint access = GENERIC_READ | (delete ? DELETE : 0u);
        SafeFileHandle h = CreateFileW(path, access, FILE_SHARE_READ, IntPtr.Zero, OPEN_EXISTING,
            FILE_FLAG_OPEN_REPARSE_POINT, IntPtr.Zero);
        if (h.IsInvalid)
        {
            int code = Marshal.GetLastWin32Error();
            h.Dispose();
            if (code == 2 || code == 3) return null; // ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
            throw new IOException("Cannot claim object, win32 error " + code);
        }
        return h;
    }

    // Creates a brand-new object without delete-on-close. Fails if the name exists (ERROR_FILE_EXISTS).
    // The returned handle is the creating handle: it is the only proof that this process created the object.
    // FILE_READ_ATTRIBUTES is requested so the identity can be read on this handle.
    public static SafeFileHandle CreateExclusive(string path)
    {
        SafeFileHandle h = CreateFileW(path, GENERIC_WRITE | DELETE | FILE_READ_ATTRIBUTES, 0, IntPtr.Zero, CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, IntPtr.Zero);
        if (h.IsInvalid)
        {
            int code = Marshal.GetLastWin32Error();
            h.Dispose();
            throw new IOException("Cannot create object exclusively, win32 error " + code);
        }
        return h;
    }

    public static byte[] ReadAll(SafeFileHandle h, int max)
    {
        MemoryStream ms = new MemoryStream();
        byte[] buf = new byte[4096];
        while (true)
        {
            uint got;
            if (!ReadFile(h, buf, (uint)buf.Length, out got, IntPtr.Zero))
                throw new IOException("Cannot read object, win32 error " + Marshal.GetLastWin32Error());
            if (got == 0) break;
            ms.Write(buf, 0, (int)got);
            if (ms.Length > max) throw new IOException("Object exceeds the recognised size");
        }
        return ms.ToArray();
    }

    public static void WriteAll(SafeFileHandle h, byte[] data)
    {
        int offset = 0;
        while (offset < data.Length)
        {
            byte[] chunk = new byte[data.Length - offset];
            Array.Copy(data, offset, chunk, 0, chunk.Length);
            uint written;
            if (!WriteFile(h, chunk, (uint)chunk.Length, out written, IntPtr.Zero))
                throw new IOException("Cannot write object, win32 error " + Marshal.GetLastWin32Error());
            if (written == 0) throw new IOException("Object write made no progress");
            offset += (int)written;
        }
        if (!FlushFileBuffers(h))
            throw new IOException("Cannot flush object, win32 error " + Marshal.GetLastWin32Error());
    }

    // Stable identity of the object behind the handle: decimal volume serial, then 32 lowercase hex digits
    // of the 128-bit file ID. Fails closed when the identity cannot be read or the file ID is all zero.
    public static string IdentityOf(SafeFileHandle h)
    {
        FILE_ID_INFO info;
        if (!GetFileInformationByHandleEx(h, FileIdInfo, out info, (uint)Marshal.SizeOf(typeof(FILE_ID_INFO))))
            throw new IOException("Cannot read object identity, win32 error " + Marshal.GetLastWin32Error());
        bool nonZero = false;
        foreach (byte b in info.FileId)
        {
            if (b != 0) { nonZero = true; break; }
        }
        if (!nonZero)
            throw new IOException("Object identity is unavailable (zero file id); refusing");
        return info.VolumeSerialNumber.ToString() + ":" +
            BitConverter.ToString(info.FileId).Replace("-", "").ToLowerInvariant();
    }

    // Object-bound rename by handle. ReplaceIfExists stays FALSE, so an occupied name fails closed.
    public static void RenameTo(SafeFileHandle h, string targetPath)
    {
        byte[] name = Encoding.Unicode.GetBytes(targetPath);
        int nameLengthOffset = IntPtr.Size == 8 ? 16 : 8;
        int nameOffset = IntPtr.Size == 8 ? 20 : 12;
        byte[] info = new byte[nameOffset + name.Length];
        byte[] lengthBytes = BitConverter.GetBytes((uint)name.Length);
        Array.Copy(lengthBytes, 0, info, nameLengthOffset, 4);
        Array.Copy(name, 0, info, nameOffset, name.Length);
        if (!SetFileInformationByHandle(h, FileRenameInfo, info, (uint)info.Length))
            throw new IOException("Cannot rename object by handle, win32 error " + Marshal.GetLastWin32Error());
    }

    // Deletion by handle: the exact object behind h is removed when its last handle closes.
    // Callers must only use this on a positively owned object (see the script header).
    public static void MarkDeleteOnClose(SafeFileHandle h)
    {
        byte[] flag = new byte[] { 1 };
        if (!SetFileInformationByHandle(h, FileDispositionInfo, flag, 1))
            throw new IOException("Cannot mark object for deletion, win32 error " + Marshal.GetLastWin32Error());
    }
}
'@
if(-not ('MJobsStartupNative' -as [type])){
  Add-Type -TypeDefinition $NativeSource -Language CSharp
}

function Test-SafeCmdPath([string]$Path){
  # Conservative whitelist: characters that could break or inject into the cmd line are refused.
  return ($Path -match '^[A-Za-z0-9 _\-\.\\:/()]+$')
}

function Test-CanonicalCheckout{
  # A linked worktree has a .git file; only the canonical checkout has a .git directory.
  return (Test-Path -LiteralPath (Join-Path $RepoRoot '.git') -PathType Container)
}

function Get-LookupAttributes([string]$Path){
  # Only a genuine not-found result means absence. Any other lookup error propagates and stops the run.
  if($InjectLookupFault){throw [UnauthorizedAccessException]::new('injected lookup fault')}
  try{
    return [IO.File]::GetAttributes($Path)
  } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
    return $null
  }
}

function Get-Sha([byte[]]$Bytes){
  $sha=[Security.Cryptography.SHA256]::Create()
  try{
    return (([BitConverter]::ToString($sha.ComputeHash($Bytes))) -replace '-','').ToLowerInvariant()
  } finally {
    $sha.Dispose()
  }
}

function Test-OwnedText([string]$Text){
  return ((($Text -split "`r?`n")) -ccontains $OwnedLine)
}

function Read-EntryAt([string]$Path){
  # ABSENT, PRESENT_OWNED (marker present) or PRESENT_FOREIGN, with identity and payload hash.
  # Directories and reparse points are always foreign.
  $attr=Get-LookupAttributes $Path
  if($null -eq $attr){return [pscustomobject]@{State='ABSENT';Text=$null;Id=$null;Sha=$null}}
  if(($attr -band [IO.FileAttributes]::Directory) -or ($attr -band [IO.FileAttributes]::ReparsePoint)){
    return [pscustomobject]@{State='PRESENT_FOREIGN';Text=$null;Id=$null;Sha=$null}
  }
  $h=[MJobsStartupNative]::OpenObject($Path,$false)
  if($null -eq $h){return [pscustomobject]@{State='ABSENT';Text=$null;Id=$null;Sha=$null}}
  try{
    $bytes=[MJobsStartupNative]::ReadAll($h,$MaxObjectBytes)
    $id=[MJobsStartupNative]::IdentityOf($h)
  } finally {
    $h.Dispose()
  }
  $text=$Ascii.GetString($bytes)
  $state='PRESENT_FOREIGN'
  if(Test-OwnedText $text){$state='PRESENT_OWNED'}
  return [pscustomobject]@{State=$state;Text=$text;Id=$id;Sha=(Get-Sha $bytes)}
}

function Test-Bound($Info,[string]$Id,[string]$Sha){
  # The held object is bound only when its identity, payload hash and marker all match the record.
  return ($Info.State -eq 'PRESENT_OWNED' -and $Info.Id -ceq $Id -and $Info.Sha -ceq $Sha)
}

function Find-OtherOwnedEntries{
  # Refuses a second owned entry under a different name, which would launch the app twice at sign-in.
  foreach($file in [IO.Directory]::GetFiles($StartupRoot,'*.cmd')){
    $name=[IO.Path]::GetFileName($file)
    if($name -eq $EntryName){continue}
    if((Read-EntryAt $file).State -eq 'PRESENT_OWNED'){$name}
  }
}

function New-EntryText{
  # No execution-policy override: the launcher runs under the user's own policy or does not run.
  return (
    "@echo off`r`n" +
    "$OwnedLine`r`n" +
    '"' + $psExe + '" -NoProfile -WindowStyle Hidden -File "' + $launcher + '" -NoOpen' + "`r`n" +
    $(if($IncludeWatchdog){
      # Hidden, non-elevated, detached; the watchdog enforces a single instance itself. Python path and
      # project/port are whitelisted/validated, so no quote or metacharacter can reach this line.
      'start "" /D "' + $RepoRoot + '" /B "' + $psExe + '" -NoProfile -WindowStyle Hidden -Command "& ''' + $WatchdogPython +
        ''' -m tools.maintenance.desktop_watchdog run --project ' + $WatchdogProject + ' --port ' + $WatchdogPort + '"' + "`r`n"
    } else {''})
  )
}

function ConvertFrom-RecordBytes($Bytes,[int]$Gen){
  # Returns the parsed record only if it is well-formed, version 1, for this entry, and at this generation.
  if($null -eq $Bytes){return $null}
  try{
    $o=($Ascii.GetString($Bytes) | ConvertFrom-Json)
  } catch {
    return $null
  }
  if($null -eq $o -or $o.v -ne 1 -or $o.gen -ne $Gen -or $o.entry -cne $EntryName){return $null}
  return $o
}

function Read-Records{
  # Valid records by ascending generation, the highest generation seen (valid or not), and the invalid count.
  $valid=New-Object System.Collections.ArrayList
  $maxGen=0
  $invalid=0
  if(-not (Test-Path -LiteralPath $StateRoot -PathType Container)){
    return [pscustomobject]@{Valid=@();MaxGen=0;Invalid=0}
  }
  foreach($file in [IO.Directory]::GetFiles($StateRoot,'ownership-*.json')){
    $name=[IO.Path]::GetFileName($file)
    if($name -notmatch '^ownership-(\d{10})\.json$'){$invalid++; continue}
    $gen=[int]$Matches[1]
    if($gen -gt $maxGen){$maxGen=$gen}
    $h=[MJobsStartupNative]::OpenObject($file,$false)
    if($null -eq $h){continue}
    $bytes=$null
    try{
      $bytes=[MJobsStartupNative]::ReadAll($h,$MaxRecordBytes)
    } catch {
      $bytes=$null
    } finally {
      $h.Dispose()
    }
    $rec=ConvertFrom-RecordBytes $bytes $gen
    if($null -eq $rec){$invalid++; continue}
    $rec | Add-Member -NotePropertyName Path -NotePropertyValue $file
    [void]$valid.Add($rec)
  }
  return [pscustomobject]@{Valid=@($valid | Sort-Object { [int]$_.gen });MaxGen=$maxGen;Invalid=$invalid}
}

function Write-Record([hashtable]$Body,[int]$Gen){
  # A new generation file. Created WITHOUT delete-on-close. If this process fails while writing a file it
  # created, the file is removed through its own creating handle; a crash can leave one unverifiable file.
  $Body['v']=1
  $Body['gen']=$Gen
  $Body['entry']=$EntryName
  $Body['repo']=$RepoRoot
  $bytes=$Ascii.GetBytes(($Body | ConvertTo-Json -Depth 6 -Compress))
  if($bytes.Length -gt $MaxRecordBytes){throw 'Ownership record exceeds the recognised size'}
  $path=Join-Path $StateRoot ('ownership-{0:D10}.json' -f $Gen)
  $h=[MJobsStartupNative]::CreateExclusive($path)
  $ok=$false
  try{
    [MJobsStartupNative]::WriteAll($h,$bytes)
    $ok=$true
  } finally {
    if(-not $ok){[MJobsStartupNative]::MarkDeleteOnClose($h)}
    $h.Dispose()
  }
}

function Set-RecordState([hashtable]$Body){
  # Writes the next generation, then supersedes every older valid generation object-bound.
  $r=Read-Records
  Write-Record $Body ($r.MaxGen+1)
  foreach($old in $r.Valid){
    Remove-RecordFile $old.Path ([int]$old.gen)
  }
}

function Remove-RecordFile([string]$Path,[int]$Gen){
  # Positively owned: a valid record of this entry at this generation, claimed and marked on the same handle.
  $h=[MJobsStartupNative]::OpenObject($Path,$true)
  if($null -eq $h){return}
  try{
    $bytes=[MJobsStartupNative]::ReadAll($h,$MaxRecordBytes)
    if($null -eq (ConvertFrom-RecordBytes $bytes $Gen)){return}
    [MJobsStartupNative]::MarkDeleteOnClose($h)
  } finally {
    $h.Dispose()
  }
}

function Remove-AllRecords{
  $r=Read-Records
  foreach($rec in $r.Valid){
    Remove-RecordFile $rec.Path ([int]$rec.gen)
  }
}

function Remove-BoundObject([string]$Path,[string]$Id,[string]$Sha,[switch]$Marked){
  # Claims the named object, proves its identity and hash on that handle, and marks that same handle.
  # Returns ABSENT or DELETED. An object that does not match the record is never marked: it throws.
  $h=[MJobsStartupNative]::OpenObject($Path,$true)
  if($null -eq $h){return 'ABSENT'}
  try{
    $bytes=[MJobsStartupNative]::ReadAll($h,$MaxObjectBytes)
    $idNow=[MJobsStartupNative]::IdentityOf($h)
    $text=$Ascii.GetString($bytes)
    if($idNow -cne $Id -or (Get-Sha $bytes) -cne $Sha -or ($Marked -and -not (Test-OwnedText $text))){
      throw "Startup-owned object does not match its record; refusing to remove it: $Path"
    }
    [MJobsStartupNative]::MarkDeleteOnClose($h)
    return 'DELETED'
  } finally {
    $h.Dispose()
  }
}

function New-Owned([string]$Id,[string]$Sha){
  return [pscustomobject]@{committed=[pscustomobject]@{id=$Id;sha=$Sha}}
}

function Resolve-Pending($Cur,$EntryNow){
  # Resolves an interrupted two-phase change from the record and the identity of the held entry object.
  $nxt=$Cur.next
  $prev=$Cur.committed
  switch($Cur.op){
    'install' {
      if($EntryNow.State -eq 'ABSENT'){
        # The positively owned stage (identity recorded) never reached the entry name: roll back.
        [void](Remove-BoundObject (Join-Path $StateRoot $nxt.stage) $nxt.id $nxt.sha)
        Remove-AllRecords
        return $null
      }
      if(Test-Bound $EntryNow $nxt.id $nxt.sha){
        Set-RecordState @{state='committed';committed=@{id=$nxt.id;sha=$nxt.sha};pending=$null}
        return (New-Owned $nxt.id $nxt.sha)
      }
      throw "An interrupted install left a startup entry that matches neither its record nor the expected object; refusing: $entry"
    }
    'update' {
      if(Test-Bound $EntryNow $nxt.id $nxt.sha){
        # The new object is installed. The retired prior object is removed by its recorded identity.
        if($Cur.retired){[void](Remove-BoundObject (Join-Path $StateRoot $Cur.retired) $prev.id $prev.sha)}
        Set-RecordState @{state='committed';committed=@{id=$nxt.id;sha=$nxt.sha};pending=$null}
        return (New-Owned $nxt.id $nxt.sha)
      }
      if($EntryNow.State -eq 'ABSENT'){
        # The prior object was retired but not reinstalled: restore it by its recorded identity, then roll back.
        if(-not $Cur.retired){throw 'An interrupted update left no entry and no retired object; refusing'}
        $rh=[MJobsStartupNative]::OpenObject((Join-Path $StateRoot $Cur.retired),$true)
        if($null -eq $rh){throw 'An interrupted update left no entry and no retired object; refusing'}
        try{
          $rb=[MJobsStartupNative]::ReadAll($rh,$MaxObjectBytes)
          if(([MJobsStartupNative]::IdentityOf($rh)) -cne $prev.id -or (Get-Sha $rb) -cne $prev.sha){
            throw 'The retired object does not match its record; refusing'
          }
          [MJobsStartupNative]::RenameTo($rh,$entry)
        } finally {
          $rh.Dispose()
        }
        $EntryNow=Read-EntryAt $entry
      }
      if(Test-Bound $EntryNow $prev.id $prev.sha){
        # Rollback: the prior object is in place, so the staged object is discarded by its recorded identity.
        [void](Remove-BoundObject (Join-Path $StateRoot $nxt.stage) $nxt.id $nxt.sha)
        Set-RecordState @{state='committed';committed=@{id=$prev.id;sha=$prev.sha};pending=$null}
        return (New-Owned $prev.id $prev.sha)
      }
      throw "An interrupted update left a startup entry that matches neither its record; refusing: $entry"
    }
    'remove' {
      if($EntryNow.State -eq 'ABSENT'){Remove-AllRecords; return $null}
      if(Test-Bound $EntryNow $prev.id $prev.sha){
        [void](Remove-BoundObject $entry $prev.id $prev.sha -Marked)
        Remove-AllRecords
        return $null
      }
      throw "An interrupted removal left a startup entry that matches neither its record; refusing: $entry"
    }
    default {throw "Unknown ownership record operation: $($Cur.op)"}
  }
}

function Settle-Ownership{
  # Returns $null when this entry is not owned, or an owned object whose identity and hash match the record.
  # Throws (fail closed) on any mismatch, copied marker, foreign record, unattributable stage or retired object,
  # or unresolvable state. Nothing unattributable is deleted, moved, or adopted.
  $r=Read-Records
  if($r.Invalid -gt $MaxInvalidRecords){
    throw "The ownership state folder holds $($r.Invalid) unverifiable files (limit $MaxInvalidRecords); manual review is required: $StateRoot"
  }
  $entryNow=Read-EntryAt $entry
  $cur=$null
  if($r.Valid.Count -gt 0){
    $cur=$r.Valid[-1]
    if($cur.repo -cne $RepoRoot){
      throw 'The ownership record belongs to another canonical checkout; refusing'
    }
  }
  $pendingUpdate=($null -ne $cur -and $cur.state -eq 'pending' -and $cur.op -eq 'update')
  $pendingOwnsStage=($null -ne $cur -and $cur.state -eq 'pending' -and $null -ne $cur.next -and $cur.next.stage -ceq $StageName)
  if((Test-Path -LiteralPath $StagePath) -and -not $pendingOwnsStage){
    throw "An unattributed stage object exists at $StagePath. It is not positively owned, so it was left untouched. Manual review is required."
  }
  if((Test-Path -LiteralPath $RetiredPath) -and -not ($pendingUpdate -and $cur.retired -ceq $RetiredName)){
    throw "An unattributed retired object exists at $RetiredPath. It is not positively owned, so it was left untouched. Manual review is required."
  }
  if($null -eq $cur){
    if($entryNow.State -ne 'ABSENT'){
      throw "The startup entry exists without a valid ownership record; refusing to adopt or remove it: $entry"
    }
    return $null
  }
  if($cur.state -eq 'committed'){
    if($entryNow.State -eq 'ABSENT'){
      # The entry was removed outside MJobs; the record is void and is discarded.
      Remove-AllRecords
      return $null
    }
    if(Test-Bound $entryNow $cur.committed.id $cur.committed.sha){
      return (New-Owned $cur.committed.id $cur.committed.sha)
    }
    throw "The startup entry does not match its ownership record (copied, replaced or edited); refusing: $entry"
  }
  if($cur.state -eq 'pending'){
    return (Resolve-Pending $cur $entryNow)
  }
  throw "Unknown ownership record state: $($cur.state)"
}

function Install-Owned([byte[]]$Bytes,[string]$Sha){
  # The stage is the fixed name for this entry. Exclusive creation fails closed if it already exists.
  $sh=$null
  $id=$null
  $recorded=$false
  $renamed=$false
  try{
    $sh=[MJobsStartupNative]::CreateExclusive($StagePath)
    [MJobsStartupNative]::WriteAll($sh,$Bytes)
    $id=[MJobsStartupNative]::IdentityOf($sh)
    Set-RecordState @{state='pending';op='install';committed=$null;next=@{id=$id;sha=$Sha;stage=$StageName};retired=$null}
    $recorded=$true
    [MJobsStartupNative]::RenameTo($sh,$entry)
    $renamed=$true
  } catch {
    if($recorded -and -not $renamed){Remove-AllRecords}
    throw
  } finally {
    if($null -ne $sh){
      # Only the stage this process created, and never after it has reached the entry name.
      if(-not $renamed){[MJobsStartupNative]::MarkDeleteOnClose($sh)}
      $sh.Dispose()
    }
  }
  Set-RecordState @{state='committed';committed=@{id=$id;sha=$Sha};pending=$null}
  Write-Output 'CREATED'
  Write-Output ('ENTRY='+$entry)
}

function Update-Owned($Own,[byte[]]$Bytes,[string]$NewSha){
  $prev=$Own.committed
  $eh=[MJobsStartupNative]::OpenObject($entry,$true)
  if($null -eq $eh){throw 'The startup entry changed during the update; nothing was modified'}
  $sh=$null
  $recorded=$false
  $movedOut=$false
  $stageRenamed=$false
  try{
    # Claim verification on the held handle, before any record or move.
    $cb=[MJobsStartupNative]::ReadAll($eh,$MaxObjectBytes)
    $claimedText=$Ascii.GetString($cb)
    if(-not (Test-OwnedText $claimedText) -or ([MJobsStartupNative]::IdentityOf($eh)) -cne $prev.id -or (Get-Sha $cb) -cne $prev.sha){
      throw "The startup entry does not match its ownership record; refusing: $entry"
    }
    $sh=[MJobsStartupNative]::CreateExclusive($StagePath)
    [MJobsStartupNative]::WriteAll($sh,$Bytes)
    $nid=[MJobsStartupNative]::IdentityOf($sh)
    Set-RecordState @{state='pending';op='update';committed=@{id=$prev.id;sha=$prev.sha};next=@{id=$nid;sha=$NewSha;stage=$StageName};retired=$RetiredName}
    $recorded=$true
    [MJobsStartupNative]::RenameTo($eh,$RetiredPath)
    $movedOut=$true
    [MJobsStartupNative]::RenameTo($sh,$entry)
    $stageRenamed=$true
    # Only after the new object is at its name is the retired prior object (still held by $eh) removed by handle.
    [MJobsStartupNative]::MarkDeleteOnClose($eh)
  } catch {
    # Restore the prior object only when the stage never reached the name. Otherwise the pending record stays,
    # and the next run resolves it from the identity of the object actually held.
    if($movedOut -and -not $stageRenamed){[MJobsStartupNative]::RenameTo($eh,$entry)}
    if($recorded -and -not $stageRenamed){
      Set-RecordState @{state='committed';committed=@{id=$prev.id;sha=$prev.sha};pending=$null}
    }
    throw
  } finally {
    if($null -ne $sh){
      if(-not $stageRenamed){[MJobsStartupNative]::MarkDeleteOnClose($sh)}
      $sh.Dispose()
    }
    $eh.Dispose()
  }
  Set-RecordState @{state='committed';committed=@{id=$nid;sha=$NewSha};pending=$null}
  Write-Output 'UPDATED'
  Write-Output ('ENTRY='+$entry)
}

# Every action needs a real folder; a missing or non-folder root is an error, never ABSENT.
if(-not(Test-Path -LiteralPath $StartupRoot -PathType Container)){
  throw "Startup folder does not exist: $StartupRoot"
}

switch($Action){
  'Status' {
    $r=Read-Records
    $e=Read-EntryAt $entry
    if($r.Valid.Count -gt 0 -and $r.Valid[-1].state -eq 'pending'){
      Write-Output 'PENDING'
    } elseif($e.State -eq 'PRESENT_OWNED') {
      $own=$r.Valid.Count -gt 0 -and (Test-Bound $e $r.Valid[-1].committed.id $r.Valid[-1].committed.sha)
      if($own){Write-Output 'PRESENT_OWNED'} else {Write-Output 'PRESENT_UNVERIFIED'}
    } else {
      Write-Output $e.State
    }
  }
  'OptIn' {
    if(-not(Test-SafeCmdPath $launcher) -or -not(Test-SafeCmdPath $psExe)){
      throw 'Path contains characters that are refused in a startup command line'
    }
    if($IncludeWatchdog){
      if(-not $WatchdogPython){
        $cmd=Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if($cmd){$WatchdogPython=$cmd.Source}
      }
      if(-not $WatchdogPython -or -not [IO.Path]::IsPathRooted($WatchdogPython) -or
         -not(Test-SafeCmdPath $WatchdogPython) -or -not(Test-Path -LiteralPath $WatchdogPython -PathType Leaf)){
        throw 'IncludeWatchdog needs an existing absolute python path with only safe characters (-WatchdogPython)'
      }
    }
    if(-not(Test-CanonicalCheckout)){
      throw "Refusing to register from a linked worktree or non-checkout folder; run from the canonical checkout: $RepoRoot"
    }
    if(-not(Test-Path -LiteralPath $launcher -PathType Leaf)){
      throw "Manual launcher is missing: $launcher"
    }
    $others=@(Find-OtherOwnedEntries)
    if($others.Count -gt 0){
      throw "Another MJobs startup entry is already registered: $($others -join ', '). Opt it out first."
    }
    if(Test-Path -LiteralPath $StateRoot){
      if(([IO.File]::GetAttributes($StateRoot)) -band [IO.FileAttributes]::ReparsePoint){
        throw "The ownership state folder is a reparse point; refusing: $StateRoot"
      }
    } else {
      [void][IO.Directory]::CreateDirectory($StateRoot)
    }
    $own=Settle-Ownership
    $text=New-EntryText
    $bytes=$Ascii.GetBytes($text)
    $newSha=Get-Sha $bytes
    if($null -ne $own){
      if($own.committed.sha -ceq $newSha){
        Write-Output 'UNCHANGED'
        break
      }
      Update-Owned $own $bytes $newSha
      break
    }
    if((Read-EntryAt $entry).State -ne 'ABSENT'){
      throw "The startup entry appeared during registration and has no ownership record; refusing: $entry"
    }
    Install-Owned $bytes $newSha
  }
  'OptOut' {
    $own=Settle-Ownership
    if($null -eq $own){Write-Output 'ABSENT'; break}
    $eh=[MJobsStartupNative]::OpenObject($entry,$true)
    if($null -eq $eh){
      Remove-AllRecords
      Write-Output 'ABSENT'
      break
    }
    try{
      $cb=[MJobsStartupNative]::ReadAll($eh,$MaxObjectBytes)
      $ownedText=$Ascii.GetString($cb)
      if(-not (Test-OwnedText $ownedText) -or ([MJobsStartupNative]::IdentityOf($eh)) -cne $own.committed.id -or (Get-Sha $cb) -cne $own.committed.sha){
        throw "The startup entry does not match its ownership record; refusing to remove it: $entry"
      }
      Set-RecordState @{state='pending';op='remove';committed=@{id=$own.committed.id;sha=$own.committed.sha};next=$null;retired=$null}
      [MJobsStartupNative]::MarkDeleteOnClose($eh)
    } finally {
      $eh.Dispose()
    }
    Remove-AllRecords
    Write-Output 'REMOVED'
  }
}
