"""Single fail-closed orchestration entry point for an approved B1 pilot window.

No Docker or GitHub adapter, journal, or pinned-auth handle is created until the
owner receipt has been checked against the local HEAD, exact documents, and time.
The owner Approval argument must come from the separately controlled store.
"""
from __future__ import annotations

import os
import ctypes
import hashlib
import json
import subprocess
import stat
from pathlib import Path
from typing import Callable

from tools.local_runner import pilot_adapters as adapters
from tools.local_runner import pilot_supervisor as supervisor
from tools.local_runner import activation_receipts as core
from tools.local_runner.activation_receipts import ReceiptRefused


def _current_head() -> str:
    """Read only the local checkout's HEAD with a small explicit environment."""
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR")
           if key in os.environ}
    try:
        result = adapters._invoke(None, ["git", "rev-parse", "--verify", "HEAD"],
                                  env=env, timeout=5, limit=128)
    except (OSError, subprocess.SubprocessError, ReceiptRefused):
        raise ReceiptRefused("local source head unavailable") from None
    head = result.stdout.decode("ascii", errors="ignore").strip()
    if result.returncode != 0 or len(head) != 40 or any(c not in "0123456789abcdef" for c in head):
        raise ReceiptRefused("local source head unavailable")
    return head


def _make_adapters(auth_config: Path, journal_path: Path):
    return (adapters.Docker(), adapters.RootWriter(),
            adapters.GitHub(auth_config=auth_config), adapters.Journal(journal_path),
            adapters.Clock())


class WindowsAdminApprovalLoader:
    """Single-use owner approval from the fixed ProgramData trust root.

    ACL inspection uses the Windows security descriptor API. If it cannot prove
    the owner and write principals for every object below ProgramData, it refuses.
    """
    ROOT = Path(r"C:\ProgramData\MJobs\B1Pilot")
    APPROVAL = ROOT / "approval.json"
    CONSUMED = ROOT / "consumed"
    _TRUSTED_SIDS = {"S-1-5-18", "S-1-5-32-544"}  # SYSTEM, built-in Administrators
    _WRITE_MASK = 0x000D0156 | 0x40000000 | 0x10000000

    def _acl_ok(self, path: Path) -> bool:
        """Reject non-admin owners and any non-admin allow ACE with write rights."""
        if os.name != "nt":
            return False
        import ctypes
        from ctypes import wintypes
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        descriptor = ctypes.c_void_p()
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        get_info = advapi.GetNamedSecurityInfoW
        get_info.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                             ctypes.POINTER(ctypes.c_void_p)]
        get_info.restype = wintypes.DWORD
        try:
            status = get_info(str(path), 1, 0x1 | 0x4, ctypes.byref(owner), None,
                              ctypes.byref(dacl), None, ctypes.byref(descriptor))
            if status != 0 or not owner.value or not dacl.value:
                return False
            sid_text = wintypes.LPWSTR()
            if not advapi.ConvertSidToStringSidW(owner, ctypes.byref(sid_text)):
                return False
            try:
                if sid_text.value not in self._TRUSTED_SIDS:
                    return False
            finally:
                kernel.LocalFree(sid_text)
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            acl = ctypes.c_void_p()
            if not advapi.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present),
                                                     ctypes.byref(acl), ctypes.byref(defaulted)):
                return False
            if not present.value or not acl.value:
                return False
            class AclInfo(ctypes.Structure):
                _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                            ("AclBytesFree", wintypes.DWORD)]
            count = AclInfo()
            if not advapi.GetAclInformation(acl, ctypes.byref(count), ctypes.sizeof(count), 2):
                return False
            for index in range(count.AceCount):
                ace = ctypes.c_void_p()
                if not advapi.GetAce(acl, index, ctypes.byref(ace)):
                    return False
                header = ctypes.string_at(ace, 8)
                ace_type, _flags, _size, mask = header[0], header[1], int.from_bytes(header[2:4], "little"), int.from_bytes(header[4:8], "little")
                if ace_type not in (0, 5, 9, 11) or not (mask & self._WRITE_MASK):
                    continue
                sid_ptr = ace.value + 8
                if ace_type in (5, 11):  # object ACEs have GUID fields before SID
                    object_flags = int.from_bytes(ctypes.string_at(ace.value + 8, 4), "little")
                    sid_ptr += 4 + (16 if object_flags & 1 else 0) + (16 if object_flags & 2 else 0)
                sid = ctypes.c_void_p(sid_ptr)
                text_sid = wintypes.LPWSTR()
                if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text_sid)):
                    return False
                try:
                    if text_sid.value not in self._TRUSTED_SIDS:
                        return False
                finally:
                    kernel.LocalFree(text_sid)
            return True
        except (AttributeError, OSError, ValueError):
            return False
        finally:
            if descriptor.value:
                kernel.LocalFree(descriptor)

    def _checked(self, path: Path, *, directory: bool) -> os.stat_result:
        info = path.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        if attrs & 0x400 or stat.S_ISLNK(info.st_mode):
            raise ReceiptRefused("approval path link refused")
        if directory != stat.S_ISDIR(info.st_mode) or (not directory and not stat.S_ISREG(info.st_mode)):
            raise ReceiptRefused("approval path type refused")
        if not self._acl_ok(path):
            raise ReceiptRefused("approval ACL refused")
        return info

    def consume(self, *, current_head: str, run_id: int, documents_sha256: str,
                now: float) -> tuple[bytes, core.Approval]:
        if os.name != "nt":
            raise ReceiptRefused("Windows owner approval store required")
        try:
            for folder in (self.ROOT.parent.parent, self.ROOT.parent, self.ROOT, self.CONSUMED):
                self._checked(folder, directory=True)
            before = self._checked(self.APPROVAL, directory=False)
            fd = adapters._secure_open(self.APPROVAL, os.O_RDONLY)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise ReceiptRefused("approval file changed")
                raw = os.read(fd, 65537)
            finally:
                os.close(fd)
            if len(raw) > 65536:
                raise ReceiptRefused("approval size refused")
            record = core.load_receipt(raw)
            if set(record) != {"approval_receipt", "approval"}:
                raise ReceiptRefused("owner approval schema refused")
            receipt_bytes = json.dumps(record["approval_receipt"], sort_keys=True,
                                       separators=(",", ":")).encode("ascii")
            approval_row = record["approval"]
            approval = core.Approval(approval_row["kind"], approval_row["receipt_sha256"])
            target = self.CONSUMED / (hashlib.sha256(raw).hexdigest() + ".consumed")
            if target.exists() or target.is_symlink():
                raise ReceiptRefused("owner approval already consumed")
            self._checked(self.APPROVAL, directory=False)
            self._checked(self.CONSUMED, directory=True)
            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
            move.restype = ctypes.c_int
            if not move(str(self.APPROVAL), str(target), 0x8):  # MOVEFILE_WRITE_THROUGH, no replace
                raise ReceiptRefused("durable approval consume failed")
            self._checked(target, directory=False)
            return receipt_bytes, approval
        except ReceiptRefused:
            raise
        except (OSError, KeyError, TypeError, ValueError):
            raise ReceiptRefused("owner approval store unavailable") from None


def run_approved_window(*, documents: supervisor.Documents, run_id: int,
                        approval_loader: supervisor.WindowApprovalLoader,
                        consumed_directory: Path,
                        auth_config: Path, journal_path: Path,
                        adapter_factory: Callable | None = None,
                        head_provider: Callable[[], str] | None = None,
                        clock=None, elevated_check=supervisor.process_is_elevated) -> dict:
    """Delegate authorization and consumption to the supervisor itself."""
    if not elevated_check():
        raise ReceiptRefused("elevated administrator process required")
    active_clock = clock or adapters.Clock()
    head = (head_provider or _current_head)()
    return supervisor.run_window(
        documents, run_id=run_id, approval_loader=approval_loader, current_head=head,
        adapter_factory=lambda: (adapter_factory or _make_adapters)(auth_config, journal_path),
        clock=active_clock, consumed_directory=consumed_directory,
        elevated_check=elevated_check)
