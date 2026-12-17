"""Attribute and remove only the capability ACEs an owned browser session added.

Why this exists: Chromium (Playwright ``launch_persistent_context``) writes an
explicit allow ACE for an AppContainer capability-group SID (``S-1-15-3-*``)
onto ``Default\\Network`` and it is inherited by ``Cookies`` and its journals.
The MJ-REQ-171 gate in ``services/documents/private_storage.py`` refuses any
non-owner trustee, so reuse of a saved profile fails closed. The gate is
unchanged. This module makes the session responsible for the ACE it caused.

Lifecycle of one owned session:

1. ``begin_session`` checks that the profile and its path to ``Default\\Network``
   contain no symlink or junction, and that no other session holds the profile
   root or left a pending-restore marker. It takes an exclusive lock file in the
   profile root, then records a baseline of every capability allow ACE on the
   cookie-store objects. The baseline is taken before the browser launches.
2. The browser runs.
3. ``OwnedBrowserSession.end`` runs after the browser has exited. It re-checks
   the path, then removes only capability allow ACEs whose exact ACE is absent
   from the baseline. An ACE that existed before launch is never removed. A new
   file created during the session has no baseline, so every capability allow
   ACE on it was added by the session.
4. Any failure in ``end`` or ``abandon`` writes a pending-restore marker in the
   profile root. The reuse gate then refuses until an operator clears it. The
   lock is released on every path.

Scope rules:

- Objects: the ``Default\\Network`` directory and its immediate regular files.
  Nothing is recursed into. Subdirectories such as ``blob_storage`` are never
  opened. A recursive walk was refused: the probe recorded access-denied there.
- Trustees: ACCESS_ALLOWED ACEs whose SID string starts with ``S-1-15-3-``.
  Chromium hashes the capability name into the SID, so an exact-SID list would
  cover only one build. The prefix is the trustee class it adds. Only ACEs that
  are new relative to the baseline are removed. Deny ACEs and every other SID
  are kept byte-for-byte, in order.
- Identity: an ACE is identified by its raw bytes (type, flags, mask, SID). A
  pre-existing ACE with the same bytes is therefore treated as pre-existing.
- Mechanism: handle-bound Win32 (CreateFileW with no-follow, GetSecurityInfo,
  SetSecurityInfo) over a rebuilt DACL. A write happens only when something is
  removed. Owner, group, SACL and the protected-DACL bit are not changed.
- Non-Windows: the store is a no-op and returns no ACEs, so attribution has
  nothing to remove. The lock and the marker still apply.

Limitation: the lock and the path checks defend against other MJobs sessions
and against ordinary reparse points. They do not defend against a hostile local
user who races the handle open. The store is not a substitute for the gate.
"""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import stat
from typing import Callable, Iterator, Protocol, Sequence


CAPABILITY_SID_PREFIX = "S-1-15-3-"
PROFILE_ROOT_NAME = "browser-profile"
LOCK_NAME = ".mjobs-cookie-acl.lock"
PENDING_NAME = ".mjobs-cookie-acl.pending"
_ACCESS_ALLOWED_ACE_TYPE = 0
_SID_OFFSET_IN_ALLOWED_ACE = 8  # ACE header (4) + access mask (4)


class BrowserProfileACLError(OSError):
    """A profile could not be attributed, locked or restored. Value-free."""


@dataclass(frozen=True)
class AclEntry:
    index: int
    ace_type: int
    sid: str  # empty for ACE types that do not carry a plain SID
    key: object  # exact ACE identity: raw ACE bytes on Windows (flags included)
    identity: object = None  # (type, sid, mask): matches inherited copies of a baseline grant


class DaclStore(Protocol):
    def read(self, path: Path) -> list[AclEntry]:
        """Return the DACL entries of one object, with no recursion."""

    def rewrite(self, path: Path, select: Callable[[Sequence[AclEntry]], frozenset[int]]) -> int:
        """Drop the selected entries from the DACL; return how many were dropped."""


def select_removals(entries: Sequence[AclEntry], *, baseline: frozenset,
                    baseline_identities: frozenset = frozenset()) -> frozenset[int]:
    """Return indexes of capability allow ACEs this session added.

    An ACE is kept when its exact bytes were in the baseline for this object, or
    when its (type, SID, mask) matches a grant that existed before launch. The
    second rule keeps an inherited copy of a pre-existing grant, which differs in
    its inherited flag but is the same grant.
    """
    return frozenset(
        entry.index for entry in entries
        if entry.ace_type == _ACCESS_ALLOWED_ACE_TYPE
        and entry.sid.startswith(CAPABILITY_SID_PREFIX)
        and entry.key not in baseline
        and (entry.identity is None or entry.identity not in baseline_identities)
    )


def _is_reparse(path: Path) -> bool:
    if os.path.islink(path):
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def _refuse_reparse_chain(profile_root: Path, profile: Path) -> None:
    """Refuse any symlink or junction on the path to the cookie store.

    Checked components are the profile root, the profile directory, ``Default``
    and ``Default\\Network``. A missing component is fine; it is created later by
    Chromium under the same checked parents.
    """
    for component in (profile_root, profile, profile / "Default",
                      profile / "Default" / "Network"):
        try:
            metadata = os.lstat(component)
        except FileNotFoundError:
            continue
        if _is_reparse(component) or not stat.S_ISDIR(metadata.st_mode):
            raise BrowserProfileACLError()


def _check_containment(profile_root: Path, profile: Path) -> None:
    if profile != profile_root and profile.parent != profile_root:
        raise BrowserProfileACLError()
    # Resolve both sides: a reparse ancestor could redirect the profile elsewhere.
    resolved_root = os.path.normcase(os.path.realpath(profile_root))
    resolved = os.path.normcase(os.path.realpath(profile))
    if not (resolved == resolved_root
            or resolved.startswith(resolved_root.rstrip(os.sep) + os.sep)):
        raise BrowserProfileACLError()


def cookie_store_objects(profile: Path) -> tuple[Path, ...]:
    """Return ``Default\\Network`` and its immediate regular files, or nothing."""
    profile = Path(profile)
    network = profile / "Default" / "Network"
    # Checks the profile directory and the Default and Network directories on the path.
    _refuse_reparse_chain(profile, profile)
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
    return tuple(objects)


def _marker_path(profile_root: Path, name: str) -> Path:
    return Path(profile_root) / name


def pending_restore(profile_root: Path) -> bool:
    return _marker_path(profile_root, PENDING_NAME).exists()


def session_blocked(profile_root: Path) -> bool:
    """True while another session holds the lock or a restore is pending."""
    return (_marker_path(profile_root, LOCK_NAME).exists()
            or pending_restore(profile_root))


def _write_marker(profile_root: Path, name: str, text: str) -> None:
    descriptor = os.open(_marker_path(profile_root, name),
                         os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


class OwnedBrowserSession:
    """One launch of the owned browser against one pinned profile."""

    def __init__(self, profile_root: Path, profile: Path, store: DaclStore,
                 baseline: dict[str, frozenset], baseline_identities: frozenset, nonce: str):
        self._profile_root = profile_root
        self._profile = profile
        self._store = store
        self._baseline = baseline
        self._baseline_identities = baseline_identities
        self._nonce = nonce
        self._closed = False

    def end(self) -> bool:
        """Remove browser-added capability ACEs after the browser has exited.

        Returns True only when every removal succeeded. On False, or on any
        error, the pending marker is written and the reuse gate stays closed.
        """
        if self._closed:
            return False
        try:
            _refuse_reparse_chain(self._profile_root, self._profile)
            for path in cookie_store_objects(self._profile):
                baseline = self._baseline.get(str(path), frozenset())
                self._store.rewrite(
                    path, lambda entries, base=baseline: select_removals(
                        entries, baseline=base, baseline_identities=self._baseline_identities))
            ok = True
        except Exception:
            ok = False
        if not ok:
            self._mark_pending()
        self._release()
        return ok

    def abandon(self) -> None:
        """Browser exit is not confirmed. Keep the gate closed until an operator clears it."""
        if self._closed:
            return
        self._mark_pending()
        self._release()

    def _mark_pending(self) -> None:
        try:
            _write_marker(self._profile_root, PENDING_NAME,
                          "ACL attribution restore pending; clear after manual verification.\n")
        except OSError:
            # The reuse gate still checks the real ACL on Windows. This record is
            # an extra fail-closed signal, not the only one.
            pass

    def _release(self) -> None:
        self._closed = True
        lock = _marker_path(self._profile_root, LOCK_NAME)
        try:
            with open(lock, encoding="utf-8") as stream:
                holds = stream.read() == self._nonce
        except OSError:
            holds = False
        if holds:
            try:
                os.unlink(lock)
            except OSError:
                pass


def begin_session(profile_root: Path, profile: Path, *, store: DaclStore | None = None) -> OwnedBrowserSession:
    """Take the lock and record the capability-ACE baseline before launch.

    Raises BrowserProfileACLError if the profile is locked, has a pending restore,
    is outside ``profile_root``, or has a symlink or junction on its cookie path.
    The caller must check that ``profile`` is the gate-resolved profile under the
    owned root. ``browser_profiles.begin_owned_browser_session`` does that.
    """
    profile_root = Path(profile_root).absolute()
    profile = Path(profile).absolute()
    _check_containment(profile_root, profile)
    _refuse_reparse_chain(profile_root, profile)
    if pending_restore(profile_root):
        raise BrowserProfileACLError()
    store = store if store is not None else _default_store()
    nonce = secrets.token_hex(16)
    lock = _marker_path(profile_root, LOCK_NAME)
    try:
        descriptor = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        # Held by another session, or the profile root does not exist.
        raise BrowserProfileACLError() from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(nonce)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        baseline = {}
        identities = set()
        for path in cookie_store_objects(profile):
            capability = [entry for entry in store.read(path)
                          if entry.ace_type == _ACCESS_ALLOWED_ACE_TYPE
                          and entry.sid.startswith(CAPABILITY_SID_PREFIX)]
            baseline[str(path)] = frozenset(entry.key for entry in capability)
            identities.update(entry.identity for entry in capability)
    except Exception:
        # Failed before launch, so no browser ran. Release without a marker.
        try:
            os.unlink(lock)
        except OSError:
            pass
        raise BrowserProfileACLError() from None
    return OwnedBrowserSession(profile_root, profile, store, baseline,
                               frozenset(identities), nonce)


class _NoStore:
    """Non-Windows store: no capability ACEs exist to attribute."""

    def read(self, path):
        return []

    def rewrite(self, path, select):
        return 0


def _default_store():
    if os.name != "nt":
        return _NoStore()
    return _Win32DaclStore()


class _Win32DaclStore:
    """Handle-bound DACL read and rewrite through advapi32/kernel32 ctypes calls."""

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
    _MAX_DWORD = 0xFFFFFFFF

    def read(self, path: Path) -> list[AclEntry]:
        with self._dacl(Path(path)) as view:
            return list(view.entries)

    def rewrite(self, path: Path, select: Callable[[Sequence[AclEntry]], frozenset[int]]) -> int:
        with self._dacl(Path(path)) as view:
            drop = select(view.entries)
            if not drop:
                return 0
            if not drop <= set(range(len(view.entries))):
                raise BrowserProfileACLError()
            view.write_without(drop)
            return len(drop)

    @contextmanager
    def _dacl(self, path: Path) -> Iterator["_DaclView"]:
        from ctypes import wintypes

        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel.CreateFileW
        create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        create_file.restype = ctypes.c_void_p
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = wintypes.BOOL
        invalid = ctypes.c_void_p(-1).value
        handle = create_file(str(path.absolute()), self._READ_CONTROL | self._WRITE_DAC,
                             self._SHARE_ALL, None, self._OPEN_EXISTING,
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
            if (get_security(handle, self._SE_FILE_OBJECT, self._DACL_SECURITY_INFORMATION,
                             None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor)) != 0
                    or not dacl.value):
                raise BrowserProfileACLError()
            try:
                view = _DaclView(advapi, kernel, handle, dacl.value)
                yield view
            finally:
                local_free = kernel.LocalFree
                local_free.argtypes = [ctypes.c_void_p]
                local_free.restype = ctypes.c_void_p
                if descriptor.value:
                    local_free(descriptor)
        finally:
            close_handle(handle)


class _DaclView:
    """Parsed DACL of one open handle; raw ACE bytes are kept for rebuilding."""

    def __init__(self, advapi, kernel, handle, dacl_address: int):
        from ctypes import wintypes

        self._advapi = advapi
        self._kernel = kernel
        self._handle = handle
        self._dacl_address = dacl_address
        header = ctypes.string_at(dacl_address, 8)
        self._revision = header[0]
        self._acl_size = int.from_bytes(header[2:4], "little")
        if self._revision not in (2, 4) or self._acl_size < 8:
            raise BrowserProfileACLError()
        size_info = (wintypes.DWORD * 3)()
        get_acl_info = advapi.GetAclInformation
        get_acl_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.c_int]
        get_acl_info.restype = wintypes.BOOL
        if not get_acl_info(dacl_address, size_info, ctypes.sizeof(size_info),
                            _Win32DaclStore._ACL_SIZE_INFORMATION):
            raise BrowserProfileACLError()
        self._raw: list[bytes] = []
        self.entries: list[AclEntry] = []
        get_ace = advapi.GetAce
        get_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        get_ace.restype = wintypes.BOOL
        convert_sid = advapi.ConvertSidToStringSidW
        convert_sid.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        convert_sid.restype = wintypes.BOOL
        local_free = kernel.LocalFree
        local_free.argtypes = [ctypes.c_void_p]
        local_free.restype = ctypes.c_void_p
        for index in range(size_info[0]):
            ace_pointer = ctypes.c_void_p()
            if not get_ace(dacl_address, index, ctypes.byref(ace_pointer)) or not ace_pointer.value:
                raise BrowserProfileACLError()
            address = ace_pointer.value
            ace_header = ctypes.string_at(address, 4)
            size = int.from_bytes(ace_header[2:4], "little")
            if size < 8:
                raise BrowserProfileACLError()
            raw = ctypes.string_at(address, size)
            self._raw.append(raw)
            sid_text = ""
            if ace_header[0] == _ACCESS_ALLOWED_ACE_TYPE:
                text = ctypes.c_void_p()
                if (not convert_sid(ctypes.c_void_p(address + _SID_OFFSET_IN_ALLOWED_ACE),
                                    ctypes.byref(text)) or not text.value):
                    raise BrowserProfileACLError()
                try:
                    sid_text = ctypes.wstring_at(text.value)
                finally:
                    local_free(text)
            mask = int.from_bytes(raw[4:8], "little")
            self.entries.append(AclEntry(
                index=index, ace_type=ace_header[0], sid=sid_text, key=raw,
                identity=(ace_header[0], sid_text, mask)))

    def write_without(self, drop: frozenset[int]) -> None:
        from ctypes import wintypes

        new_acl = ctypes.create_string_buffer(self._acl_size)
        initialize = self._advapi.InitializeAcl
        initialize.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD]
        initialize.restype = wintypes.BOOL
        add_ace = self._advapi.AddAce
        add_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                            ctypes.c_void_p, wintypes.DWORD]
        add_ace.restype = wintypes.BOOL
        if not initialize(new_acl, self._acl_size, self._revision):
            raise BrowserProfileACLError()
        for index, raw in enumerate(self._raw):
            if index in drop:
                continue
            buffer = ctypes.create_string_buffer(raw, len(raw))
            if not add_ace(new_acl, self._revision, _Win32DaclStore._MAX_DWORD, buffer, len(raw)):
                raise BrowserProfileACLError()
        set_security = self._advapi.SetSecurityInfo
        set_security.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.DWORD,
                                 ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        set_security.restype = wintypes.DWORD
        # Only the DACL is supplied. Owner, group, SACL and protected-DACL state are unchanged.
        if set_security(self._handle, _Win32DaclStore._SE_FILE_OBJECT,
                        _Win32DaclStore._DACL_SECURITY_INFORMATION,
                        None, None, new_acl, None) != 0:
            raise BrowserProfileACLError()
