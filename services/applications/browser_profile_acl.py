"""Remove Chromium's capability-SID allow ACEs from one saved profile's cookie store.

Why this exists: Chromium (Playwright ``launch_persistent_context``) writes an
explicit allow ACE for an AppContainer capability-group SID onto
``Default\\Network`` and it is inherited by ``Cookies`` and its journals. The
MJ-REQ-171 gate in ``services/documents/private_storage.py`` correctly refuses
any non-owner trustee, so every reuse of a saved profile fails closed with
BROWSER_PROFILE_UNSAFE. The gate is deliberately unchanged. This module removes
only the ACE Chromium added, after the owned browser has exited and again before
the gate, so the unchanged gate then verifies the store.

Scope, and why each rule is the narrowest that works:

- Objects: the ``Default\\Network`` directory and its immediate regular files
  (the cookie database and its journals). Nothing below them is visited and
  nothing outside them is opened. A recursive walk was refused: the probe
  recorded access-denied on ``Default\\blob_storage``.
- Trustees: only ACCESS_ALLOWED ACEs whose SID string starts with
  ``S-1-15-3-``. That is the capability-group SID form. Chromium hashes the
  capability name into the SID, so an exact-SID list would cover only one
  Chromium build. The prefix is the class of trustee Chromium adds. It is
  matched only on these objects, and no other trustee is ever matched.
  Deny ACEs, owner, SYSTEM, Administrators, the current user and every other
  SID are copied byte-for-byte and kept in their original order.
- Inherited copies: on a file the ACE arrives as an inherited copy of the
  directory's ACE. The gate reads the effective DACL on the handle, so the copy
  on each object is removed as well as the directory's ACE, which keeps it from
  being propagated again.
- Mechanism: handle-bound Win32 (CreateFileW with no-follow, GetSecurityInfo,
  SetSecurityInfo) over a rebuilt DACL. A write happens only when at least one
  ACE matches. Inheritance control flags are left as they are.
- Failure: any ACL error returns False. The caller refuses reuse with
  BROWSER_PROFILE_UNSAFE. A failed restore is never treated as success.

Non-Windows: a no-op that returns True. Unit tests inject a fake ``DaclStore``.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Callable, Protocol, Sequence


CAPABILITY_SID_PREFIX = "S-1-15-3-"
_ACCESS_ALLOWED_ACE_TYPE = 0
_SID_OFFSET_IN_ALLOWED_ACE = 8  # ACE header (4) + access mask (4)


class BrowserProfileACLError(OSError):
    """A cookie-store object could not be examined or rewritten safely."""


@dataclass(frozen=True)
class AclEntry:
    index: int
    ace_type: int
    sid: str  # empty for ACE types that do not carry a plain SID


def select_removals(entries: Sequence[AclEntry]) -> frozenset[int]:
    """Return the indexes of ACEs to drop: allow ACEs for capability SIDs only."""
    return frozenset(
        entry.index for entry in entries
        if entry.ace_type == _ACCESS_ALLOWED_ACE_TYPE
        and entry.sid.startswith(CAPABILITY_SID_PREFIX)
    )


class DaclStore(Protocol):
    def rewrite(self, path: Path, select: Callable[[Sequence[AclEntry]], frozenset[int]]) -> int:
        """Drop the selected ACEs from ``path``'s DACL; return how many were dropped."""


def _is_reparse(path: Path) -> bool:
    if os.path.islink(path):
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def cookie_store_objects(profile: Path) -> tuple[Path, ...]:
    """Return ``Default\\Network`` and its immediate regular files, or nothing."""
    network = Path(profile) / "Default" / "Network"
    try:
        metadata = os.lstat(network)
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(metadata.st_mode) or _is_reparse(network):
        raise BrowserProfileACLError()
    objects = [network]
    with os.scandir(network) as entries:
        for entry in entries:
            if entry.is_symlink():
                raise BrowserProfileACLError()
            if entry.is_file(follow_symlinks=False):
                objects.append(Path(entry.path))
            # Subdirectories are not part of the cookie store and are not visited.
    return tuple(objects)


def restore_cookie_store_acls(profile: Path, *, store: DaclStore | None = None) -> bool:
    """Remove capability allow ACEs from the cookie store; True when none remain
    to be removed by this call. Returns False on any failure so the caller refuses
    reuse. Callers must invoke this only after the owned browser has exited."""
    if store is None:
        if os.name != "nt":
            return True
        store = _Win32DaclStore()
    try:
        for path in cookie_store_objects(profile):
            store.rewrite(path, select_removals)
    except Exception:
        # Value-free: OS errors can carry local profile paths.
        return False
    return True


class _Win32DaclStore:
    """Handle-bound DACL rewrite via advapi32/kernel32 ctypes calls."""

    _SE_FILE_OBJECT = 1
    _DACL_SECURITY_INFORMATION = 0x00000004
    _READ_CONTROL = 0x00020000
    _WRITE_DAC = 0x00040000
    _SHARE_ALL = 0x00000007
    _OPEN_EXISTING = 3
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    _FILE_ATTRIBUTE_TAG_INFO = 9
    _ACL_SIZE_INFORMATION = 2
    _ACL_REVISION = 2
    _MAX_DWORD = 0xFFFFFFFF

    def rewrite(self, path: Path, select: Callable[[Sequence[AclEntry]], frozenset[int]]) -> int:
        from ctypes import wintypes

        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel.CreateFileW
        create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p]
        create_file.restype = ctypes.c_void_p
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = wintypes.BOOL
        invalid = ctypes.c_void_p(-1).value
        handle = create_file(str(Path(path).absolute()),
                             self._READ_CONTROL | self._WRITE_DAC, self._SHARE_ALL, None,
                             self._OPEN_EXISTING,
                             self._FILE_FLAG_BACKUP_SEMANTICS | self._FILE_FLAG_OPEN_REPARSE_POINT,
                             None)
        if handle in (None, 0, invalid):
            raise BrowserProfileACLError()
        try:
            class ATTRIBUTE_TAG_INFO(ctypes.Structure):
                _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

            info = ATTRIBUTE_TAG_INFO()
            get_info = kernel.GetFileInformationByHandleEx
            get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            get_info.restype = wintypes.BOOL
            if (not get_info(handle, self._FILE_ATTRIBUTE_TAG_INFO, ctypes.byref(info),
                             ctypes.sizeof(info))
                    or info.attributes & self._FILE_ATTRIBUTE_REPARSE_POINT):
                raise BrowserProfileACLError()

            get_security = advapi.GetSecurityInfo
            get_security.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.DWORD,
                                     ctypes.c_void_p, ctypes.c_void_p,
                                     ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
                                     ctypes.POINTER(ctypes.c_void_p)]
            get_security.restype = wintypes.DWORD
            dacl = ctypes.c_void_p()
            descriptor = ctypes.c_void_p()
            status = get_security(handle, self._SE_FILE_OBJECT, self._DACL_SECURITY_INFORMATION,
                                  None, None, ctypes.byref(dacl), None,
                                  ctypes.byref(descriptor))
            if status != 0 or not dacl.value:
                raise BrowserProfileACLError()
            try:
                return self._rewrite_dacl(advapi, kernel, handle, dacl.value, select)
            finally:
                local_free = kernel.LocalFree
                local_free.argtypes = [ctypes.c_void_p]
                local_free.restype = ctypes.c_void_p
                if descriptor.value:
                    local_free(descriptor)
        finally:
            close_handle(handle)

    def _rewrite_dacl(self, advapi, kernel, handle, dacl_address: int,
                      select: Callable[[Sequence[AclEntry]], frozenset[int]]) -> int:
        from ctypes import wintypes

        header = ctypes.string_at(dacl_address, 8)
        acl_revision = header[0]
        acl_size = int.from_bytes(header[2:4], "little")
        if acl_revision not in (2, 4) or acl_size < 8:
            raise BrowserProfileACLError()

        size_info = (wintypes.DWORD * 3)()
        get_acl_info = advapi.GetAclInformation
        get_acl_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
        get_acl_info.restype = wintypes.BOOL
        if not get_acl_info(dacl_address, size_info, ctypes.sizeof(size_info),
                            self._ACL_SIZE_INFORMATION):
            raise BrowserProfileACLError()
        ace_count = size_info[0]

        get_ace = advapi.GetAce
        get_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        get_ace.restype = wintypes.BOOL
        convert_sid = advapi.ConvertSidToStringSidW
        convert_sid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        convert_sid.restype = wintypes.BOOL
        local_free = kernel.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p

        raw_aces: list[bytes] = []
        entries: list[AclEntry] = []
        for index in range(ace_count):
            ace_pointer = ctypes.c_void_p()
            if not get_ace(dacl_address, index, ctypes.byref(ace_pointer)) or not ace_pointer.value:
                raise BrowserProfileACLError()
            ace_address = ace_pointer.value
            ace_header = ctypes.string_at(ace_address, 4)
            ace_size = int.from_bytes(ace_header[2:4], "little")
            if ace_size < 8:
                raise BrowserProfileACLError()
            raw_aces.append(ctypes.string_at(ace_address, ace_size))
            sid_text = ""
            if ace_header[0] == _ACCESS_ALLOWED_ACE_TYPE:
                text = ctypes.c_void_p()
                sid_pointer = ctypes.c_void_p(ace_address + _SID_OFFSET_IN_ALLOWED_ACE)
                if not convert_sid(sid_pointer, ctypes.byref(text)) or not text.value:
                    raise BrowserProfileACLError()
                try:
                    sid_text = ctypes.wstring_at(text.value)
                finally:
                    local_free(text)
            entries.append(AclEntry(index=index, ace_type=ace_header[0], sid=sid_text))

        drop = select(entries)
        if not drop:
            return 0
        if not drop <= set(range(ace_count)):
            raise BrowserProfileACLError()

        new_acl = ctypes.create_string_buffer(acl_size)
        initialize = advapi.InitializeAcl
        initialize.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
        initialize.restype = wintypes.BOOL
        add_ace = advapi.AddAce
        add_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                            ctypes.c_void_p, wintypes.DWORD]
        add_ace.restype = wintypes.BOOL
        if not initialize(new_acl, acl_size, acl_revision):
            raise BrowserProfileACLError()
        for index, raw in enumerate(raw_aces):
            if index in drop:
                continue
            buffer = ctypes.create_string_buffer(raw, len(raw))
            if not add_ace(new_acl, acl_revision, self._MAX_DWORD, buffer, len(raw)):
                raise BrowserProfileACLError()

        set_security = advapi.SetSecurityInfo
        set_security.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.DWORD,
                                 ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        set_security.restype = wintypes.DWORD
        # Only the DACL is supplied. Owner, group, SACL and the protected-DACL
        # control bit are left unchanged.
        if set_security(handle, self._SE_FILE_OBJECT, self._DACL_SECURITY_INFORMATION,
                        None, None, new_acl, None) != 0:
            raise BrowserProfileACLError()
        return len(drop)
