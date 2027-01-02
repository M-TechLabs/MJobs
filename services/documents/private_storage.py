"""Read-only admission checks for private document-storage entries.

POSIX callers retain their existing mode-bit checks. Windows callers inspect
the security descriptor attached to the directory/file handle that they will
use; ACLs are never changed here.
"""
from __future__ import annotations

import ctypes
import hashlib
import hmac
import os
from pathlib import Path


class PrivateStorageError(ValueError):
    """A storage entry cannot be proven private for its owning process."""


class PrivateStorageCreationError(PrivateStorageError):
    """An app-owned directory could not be created atomically."""


def _win32():
    if os.name != "nt":
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    return advapi, kernel, wintypes


def _token_user_sid(advapi, kernel, wintypes):
    token = wintypes.HANDLE()
    open_process_token = advapi.OpenProcessToken
    open_process_token.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.HANDLE)]
    open_process_token.restype = wintypes.BOOL
    get_current_process = kernel.GetCurrentProcess
    get_current_process.restype = wintypes.HANDLE
    if not open_process_token(get_current_process(), 0x0008, ctypes.byref(token)):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    try:
        get_information = advapi.GetTokenInformation
        get_information.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        get_information.restype = wintypes.BOOL
        size = wintypes.DWORD()
        get_information(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not size.value:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        buffer = ctypes.create_string_buffer(size.value)
        if not get_information(token, 1, buffer, size.value, ctypes.byref(size)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        class TOKEN_USER(ctypes.Structure):
            _fields_ = [("user_sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]
        sid = ctypes.cast(buffer, ctypes.POINTER(TOKEN_USER)).contents.user_sid
        if not sid:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        buffer_start = ctypes.addressof(buffer)
        sid_start = ctypes.cast(sid, ctypes.c_void_p).value
        if sid_start is None or not buffer_start <= sid_start <= buffer_start + size.value - 8:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        sid_header = ctypes.string_at(sid_start, 8)
        sid_length = 8 + 4 * sid_header[1]
        if (sid_header[0] != 1 or sid_header[1] > 15
                or sid_start + sid_length > buffer_start + size.value):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        return ctypes.string_at(sid_start, sid_length)
    finally:
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        close_handle(token)


def _well_known_sid(advapi, kind, wintypes):
    create = advapi.CreateWellKnownSid
    create.argtypes = [ctypes.c_int, wintypes.LPVOID, wintypes.LPVOID,
                       ctypes.POINTER(wintypes.DWORD)]
    create.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(68)
    length = wintypes.DWORD(len(buffer))
    if not create(kind, None, buffer, ctypes.byref(length)):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    return buffer.raw[:length.value]


def _parse_acl_ace_sids(acl_header: bytes, *, bytes_in_use: int,
                        bytes_free: int, reported_count: int, read_range):
    """Parse only bounded simple allow/deny ACEs from a trusted ACL handle.

    ``read_range(offset, length)`` is called only after the requested extent is
    proven to fit both AclSize and AclBytesInUse. It must return exactly that
    many bytes. This interface also lets synthetic tests enforce read bounds.
    """
    if (len(acl_header) != 8 or acl_header[0] not in (2, 4)
            or acl_header[1] != 0 or acl_header[6:8] != b"\x00\x00"
            or type(bytes_in_use) is not int or type(bytes_free) is not int
            or type(reported_count) is not int or bytes_in_use < 0
            or bytes_free < 0 or not 0 <= reported_count <= 0xFFFF):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    acl_size = int.from_bytes(acl_header[2:4], "little")
    header_count = int.from_bytes(acl_header[4:6], "little")
    if (acl_size < 8 or bytes_in_use < 8 or bytes_in_use > acl_size
            or bytes_in_use + bytes_free != acl_size
            or header_count != reported_count
            or reported_count > (bytes_in_use - 8) // 16):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

    def bounded_read(offset, length):
        if (type(offset) is not int or type(length) is not int or offset < 8
                or length < 0 or offset + length > bytes_in_use
                or offset + length > acl_size):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        result = read_range(offset, length)
        if not isinstance(result, bytes) or len(result) != length:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        return result

    trustees = []
    offset = 8
    supported_flags = 0x01 | 0x02 | 0x04 | 0x08 | 0x10
    for _ in range(reported_count):
        ace_header = bounded_read(offset, 4)
        ace_type, ace_flags = ace_header[0], ace_header[1]
        ace_size = int.from_bytes(ace_header[2:4], "little")
        if (ace_type not in (0, 1) or ace_flags & ~supported_flags
                or ace_size < 16 or offset + ace_size > bytes_in_use
                or offset + ace_size > acl_size):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        inheritance = ace_flags & (0x01 | 0x02)
        if ((ace_flags & 0x04 and not inheritance)
                or (ace_flags & 0x08 and not inheritance)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        sid_header = bounded_read(offset + 8, 8)
        sid_revision, subauthority_count = sid_header[0], sid_header[1]
        sid_size = 8 + 4 * subauthority_count
        if (sid_revision != 1 or subauthority_count > 15
                or ace_size != 8 + sid_size):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        sid = bounded_read(offset + 8, sid_size)
        trustees.append((ace_type, ace_flags, sid))
        offset += ace_size
    if offset != bytes_in_use:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    return trustees


def _parse_self_relative_descriptor(descriptor: bytes):
    """Validate the complete caller-bounded owner/DACL layout before copies."""
    if not isinstance(descriptor, bytes) or not 20 <= len(descriptor) <= 1024 * 1024:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    if descriptor[0] != 1:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    control = int.from_bytes(descriptor[2:4], "little")
    if not (control & 0x8000) or not (control & 0x0004):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    owner_offset, group_offset = (int.from_bytes(descriptor[4:8], "little"),
                                  int.from_bytes(descriptor[8:12], "little"))
    sacl_offset, dacl_offset = (int.from_bytes(descriptor[12:16], "little"),
                                int.from_bytes(descriptor[16:20], "little"))
    if (owner_offset < 20 or (group_offset != 0 and group_offset < 20)
            or sacl_offset != 0
            or dacl_offset < 20 or owner_offset + 8 > len(descriptor)
            or dacl_offset + 8 > len(descriptor)):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

    def sid_size_at(offset):
        if offset < 20 or offset + 8 > len(descriptor):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        revision, subauthority_count = descriptor[offset:offset + 2]
        size = 8 + 4 * subauthority_count
        if (revision != 1 or subauthority_count > 15
                or offset + size > len(descriptor)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        return size

    owner_size = sid_size_at(owner_offset)
    group_size = sid_size_at(group_offset) if group_offset else 0
    if owner_offset < dacl_offset + 8 and dacl_offset < owner_offset + owner_size:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    if group_offset and (group_offset < dacl_offset + 8
                         and dacl_offset < group_offset + group_size):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    acl_header = descriptor[dacl_offset:dacl_offset + 8]
    acl_revision, acl_flags = acl_header[:2]
    acl_size = int.from_bytes(acl_header[2:4], "little")
    ace_count = int.from_bytes(acl_header[4:6], "little")
    if (acl_revision not in (2, 4) or acl_flags != 0 or acl_header[6:8] != b"\x00\x00"
            or acl_size < 8 or dacl_offset + acl_size > len(descriptor)
            or ace_count > (acl_size - 8) // 16):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    components = [(owner_offset, owner_offset + owner_size),
                  (dacl_offset, dacl_offset + acl_size)]
    if group_offset:
        components.append((group_offset, group_offset + group_size))
    for index, (start, end) in enumerate(components):
        if any(start < other_end and other_start < end
               for other_start, other_end in components[index + 1:]):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    return descriptor[owner_offset:owner_offset + owner_size], acl_header, dacl_offset, acl_size


def _dacl_sid_sets(handle, *, chromium_log: bool = False):
    """Return owner and trustees, recognising one exact log-only restriction."""
    advapi, kernel, wintypes = _win32()
    get_security = advapi.GetSecurityInfo
    get_security.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                             ctypes.POINTER(wintypes.LPVOID),
                             ctypes.POINTER(wintypes.LPVOID),
                             ctypes.POINTER(wintypes.LPVOID),
                             ctypes.POINTER(wintypes.LPVOID),
                             ctypes.POINTER(wintypes.LPVOID)]
    get_security.restype = wintypes.DWORD
    owner = wintypes.LPVOID()
    dacl = wintypes.LPVOID()
    descriptor = wintypes.LPVOID()
    # SE_FILE_OBJECT; OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION.
    result = get_security(handle, 1, 0x00000001 | 0x00000004,
                          ctypes.byref(owner), None, ctypes.byref(dacl), None,
                          ctypes.byref(descriptor))
    if result != 0 or not owner or not dacl or not descriptor:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    try:
        get_sd_length = advapi.GetSecurityDescriptorLength
        get_sd_length.argtypes = [wintypes.LPVOID]
        get_sd_length.restype = wintypes.DWORD
        descriptor_length = get_sd_length(descriptor)
        if not 20 <= descriptor_length <= 1024 * 1024:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        descriptor_address = ctypes.cast(descriptor, ctypes.c_void_p).value
        owner_address = ctypes.cast(owner, ctypes.c_void_p).value
        dacl_address = ctypes.cast(dacl, ctypes.c_void_p).value
        if descriptor_address is None or owner_address is None or dacl_address is None:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        descriptor_end = descriptor_address + descriptor_length
        if not (descriptor_address <= owner_address <= descriptor_end - 8
                and descriptor_address <= dacl_address <= descriptor_end - 8):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        # Bound the copy by the Win32-reported descriptor length, then verify
        # its self-relative component offsets match the API-returned pointers.
        descriptor_bytes = ctypes.string_at(descriptor_address, descriptor_length)
        owner_sid, acl_header, dacl_offset, acl_size = _parse_self_relative_descriptor(
            descriptor_bytes)
        owner_offset = int.from_bytes(descriptor_bytes[4:8], "little")
        if (descriptor_address + owner_offset != owner_address
                or descriptor_address + dacl_offset != dacl_address):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        class ACL_SIZE_INFORMATION(ctypes.Structure):
            _fields_ = [("ace_count", wintypes.DWORD), ("bytes_in_use", wintypes.DWORD),
                        ("bytes_free", wintypes.DWORD)]
        acl_info = ACL_SIZE_INFORMATION()
        get_acl_info = advapi.GetAclInformation
        get_acl_info.argtypes = [wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD,
                                 ctypes.c_int]
        get_acl_info.restype = wintypes.BOOL
        if not get_acl_info(dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), 2):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        if (acl_info.bytes_in_use > acl_size or acl_info.bytes_in_use < 8
                or acl_info.bytes_in_use + acl_info.bytes_free != acl_size):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        def read_acl_range(offset, length):
            if (type(offset) is not int or type(length) is not int or offset < 8
                    or length < 0 or offset + length > acl_info.bytes_in_use
                    or offset + length > acl_size):
                raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
            start = dacl_offset + offset
            if start + length > descriptor_length:
                raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
            return descriptor_bytes[start:start + length]

        trustees = _parse_acl_ace_sids(
            acl_header, bytes_in_use=acl_info.bytes_in_use,
            bytes_free=acl_info.bytes_free, reported_count=acl_info.ace_count,
            read_range=read_acl_range,
        )
        if chromium_log and trustees and trustees[0][0] == 1:
            # Chromium marks its log non-executable. Accept only a leading,
            # explicit ACCESS_DENIED_ACE for FILE_EXECUTE (0x20), Everyone
            # (S-1-1-0). No grant, inherited ACE or other deny is exempt.
            deny_execute = bytes.fromhex("01001400 20000000 0101000000000001 00000000")
            if read_acl_range(8, len(deny_execute)) == deny_execute:
                trustees = trustees[1:]
        return owner_sid, trustees
    finally:
        local_free = kernel.LocalFree
        local_free.argtypes = [wintypes.LPVOID]
        local_free.restype = wintypes.LPVOID
        local_free(descriptor)


def _check_acl(handle, *, directory: bool, chromium_log: bool = False):
    advapi, kernel, wintypes = _win32()
    if chromium_log and not directory:
        owner, trustees = _dacl_sid_sets(handle, chromium_log=True)
    else:
        owner, trustees = _dacl_sid_sets(handle)
    current_user = _token_user_sid(advapi, kernel, wintypes)
    system = _well_known_sid(advapi, 22, wintypes)  # WinLocalSystemSid
    administrators = _well_known_sid(advapi, 26, wintypes)  # WinBuiltinAdministratorsSid
    creator_owner = _well_known_sid(advapi, 3, wintypes)  # WinCreatorOwnerSid
    if not verify_acl_policy(owner, trustees, current_user_sid=current_user,
                             system_sid=system, administrators_sid=administrators,
                             creator_owner_sid=creator_owner, directory=directory):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")


def file_handle_acl_verdict(handle) -> str:
    """Read-only DACL verdict for an open Windows file handle: private, broad or unknown.

    ``broad`` means the handle's effective grants could not be proven owner-private
    (including inherited grants). ``unknown`` means the check itself could not run.
    Nothing here changes an ACL, and no SIDs or paths are returned.
    """
    try:
        _check_acl(handle, directory=False)
    except PrivateStorageError:
        return "broad"
    except Exception:
        return "unknown"
    return "private"


def restrict_file_descriptor_to_current_user(descriptor: int) -> None:
    """Restrict an open Windows file to the current token user with a protected DACL.

    The already-open descriptor is reopened by Win32 ``ReOpenFile`` with
    ``WRITE_DAC`` access, so the change is bound to the exact file object rather
    than a re-resolved path. The new DACL is protected from inheritance and
    grants full control only to the running account. Any failure raises the
    fixed, value-free ``PRIVATE_FILE_ACL_FAILED`` error. Non-Windows callers are
    a no-op: their existing POSIX mode checks remain authoritative.
    """
    if os.name != "nt":
        return
    if type(descriptor) is not int or descriptor < 0:
        raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")
    advapi = kernel = wintypes = None
    reopened_value = None
    sid_text = None
    descriptor_ptr = None
    try:
        import msvcrt

        advapi, kernel, wintypes = _win32()
        original = msvcrt.get_osfhandle(descriptor)
        invalid = ctypes.c_void_p(-1).value
        if original is None or original == invalid:
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")
        reopen = kernel.ReOpenFile
        reopen.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                           wintypes.DWORD]
        reopen.restype = wintypes.HANDLE
        reopened = reopen(wintypes.HANDLE(original),
                          0x00040000 | 0x00020000,  # WRITE_DAC | READ_CONTROL
                          0x00000007, 0)  # share read/write/delete
        reopened_value = getattr(reopened, "value", reopened)
        if reopened_value is None or reopened_value == invalid:
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")

        current_sid = _token_user_sid(advapi, kernel, wintypes)
        sid_buffer = ctypes.create_string_buffer(current_sid)
        sid_text = wintypes.LPWSTR()
        convert_sid = advapi.ConvertSidToStringSidW
        convert_sid.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        convert_sid.restype = wintypes.BOOL
        if not convert_sid(sid_buffer, ctypes.byref(sid_text)) or not sid_text:
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")

        sddl = f"D:P(A;;FA;;;{sid_text.value})"
        convert_sddl = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert_sddl.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.LPVOID),
                                 ctypes.POINTER(wintypes.DWORD)]
        convert_sddl.restype = wintypes.BOOL
        descriptor_ptr = wintypes.LPVOID()
        descriptor_size = wintypes.DWORD()
        if not convert_sddl(sddl, 1, ctypes.byref(descriptor_ptr),
                            ctypes.byref(descriptor_size)):
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")
        get_dacl = advapi.GetSecurityDescriptorDacl
        get_dacl.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL),
                             ctypes.POINTER(wintypes.LPVOID),
                             ctypes.POINTER(wintypes.BOOL)]
        get_dacl.restype = wintypes.BOOL
        present = wintypes.BOOL()
        dacl = wintypes.LPVOID()
        defaulted = wintypes.BOOL()
        if (not get_dacl(descriptor_ptr, ctypes.byref(present),
                         ctypes.byref(dacl), ctypes.byref(defaulted))
                or not present or not dacl):
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")

        set_security = advapi.SetSecurityInfo
        set_security.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                 wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                                 wintypes.LPVOID]
        set_security.restype = wintypes.DWORD
        # SE_FILE_OBJECT; DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION.
        if set_security(wintypes.HANDLE(reopened_value), 1,
                        0x00000004 | 0x80000000,
                        None, None, dacl, None) != 0:
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")
        if file_handle_acl_verdict(original) != "private":
            raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED")
    except PrivateStorageError:
        raise
    except Exception:
        raise PrivateStorageError("PRIVATE_FILE_ACL_FAILED") from None
    finally:
        if kernel is not None and wintypes is not None:
            try:
                local_free = kernel.LocalFree
                local_free.argtypes = [wintypes.LPVOID]
                local_free.restype = wintypes.LPVOID
                if getattr(descriptor_ptr, "value", None):
                    local_free(descriptor_ptr)
                if sid_text:
                    local_free(sid_text)
                if reopened_value is not None:
                    close_handle = kernel.CloseHandle
                    close_handle.argtypes = [wintypes.HANDLE]
                    close_handle.restype = wintypes.BOOL
                    close_handle(wintypes.HANDLE(reopened_value))
            except Exception:
                pass


def restrict_directory_path_to_current_user(path: str | Path) -> None:
    """Protect an existing directory DACL and preserve its descendants.

    The path is opened as a directory reparse-point handle and the DACL update
    is applied to that exact object. The new protected DACL grants the current
    user, LocalSystem, and Administrators full control, with child inheritance.
    Callers must independently bound the path and recurse only into admitted
    application-owned directories.
    """
    if os.name != "nt":
        return
    target = Path(path)
    advapi = kernel = wintypes = None
    handle_value = None
    descriptor = None
    sid_text = None
    try:
        advapi, kernel, wintypes = _win32()
        create_file = kernel.CreateFileW
        create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
        create_file.restype = wintypes.HANDLE
        handle = create_file(str(target.absolute()), 0x00040000 | 0x00020000 | 0x00000080,
                             0x00000007, None, 3, 0x02000000 | 0x00200000, None)
        invalid = ctypes.c_void_p(-1).value
        handle_value = getattr(handle, "value", handle)
        if handle_value is None or handle_value == invalid:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        class ATTRIBUTE_TAG_INFO(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]
        info = ATTRIBUTE_TAG_INFO()
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                             wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        if (not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
                or not (info.attributes & 0x10) or info.attributes & 0x400):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        current_sid = _token_user_sid(advapi, kernel, wintypes)
        owner_sid, _ = _dacl_sid_sets(handle_value)
        if owner_sid != current_sid:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        sid_buffer = ctypes.create_string_buffer(current_sid)
        sid_text = wintypes.LPWSTR()
        convert_sid = advapi.ConvertSidToStringSidW
        convert_sid.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        convert_sid.restype = wintypes.BOOL
        if not convert_sid(sid_buffer, ctypes.byref(sid_text)) or not sid_text:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        sddl = f"D:P(A;OICI;GA;;;{sid_text.value})(A;OICI;GA;;;SY)(A;OICI;GA;;;BA)"
        convert_sddl = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert_sddl.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.LPVOID),
                                 ctypes.POINTER(wintypes.DWORD)]
        convert_sddl.restype = wintypes.BOOL
        descriptor = wintypes.LPVOID()
        descriptor_size = wintypes.DWORD()
        if not convert_sddl(sddl, 1, ctypes.byref(descriptor), ctypes.byref(descriptor_size)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        present = wintypes.BOOL()
        dacl = wintypes.LPVOID()
        defaulted = wintypes.BOOL()
        get_dacl = advapi.GetSecurityDescriptorDacl
        get_dacl.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL),
                             ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.BOOL)]
        get_dacl.restype = wintypes.BOOL
        if (not get_dacl(descriptor, ctypes.byref(present), ctypes.byref(dacl),
                         ctypes.byref(defaulted)) or not present or not dacl):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        set_security = advapi.SetSecurityInfo
        set_security.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                 wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                                 wintypes.LPVOID]
        set_security.restype = wintypes.DWORD
        if set_security(wintypes.HANDLE(handle_value), 1, 0x00000004 | 0x80000000,
                        None, None, dacl, None) != 0:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        _check_acl(handle_value, directory=True)
    except PrivateStorageError:
        raise
    except Exception:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE") from None
    finally:
        if kernel is not None and wintypes is not None:
            try:
                if descriptor and getattr(descriptor, "value", None):
                    local_free = kernel.LocalFree
                    local_free.argtypes = [wintypes.LPVOID]
                    local_free.restype = wintypes.LPVOID
                    local_free(descriptor)
                if sid_text:
                    local_free = kernel.LocalFree
                    local_free.argtypes = [wintypes.LPVOID]
                    local_free.restype = wintypes.LPVOID
                    local_free(sid_text)
                if handle_value is not None:
                    close_handle = kernel.CloseHandle
                    close_handle.argtypes = [wintypes.HANDLE]
                    close_handle.restype = wintypes.BOOL
                    close_handle(wintypes.HANDLE(handle_value))
            except Exception:
                pass


def require_private_directory(path: str | Path) -> None:
    """Prove the directory itself and its effective grants are owner-private."""
    if os.name != "nt":
        return
    try:
        _require_private_directory_windows(path)
    except PrivateStorageError:
        raise
    except Exception:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE") from None


def create_private_directory(path: str | Path, *, create_parents: bool = False,
                             create_only: bool = False) -> None:
    """Create one app-owned leaf with a private DACL, never repair an existing ACL.

    Windows parents, when requested, are created with the historical ordinary
    mkdir behavior; only the exact new leaf gets a protected creation-time DACL.
    Existing leaves are admitted read-only and rejected if broad or reparse.
    ``create_only`` refuses an existing leaf on both Windows and POSIX.
    """
    if type(create_only) is not bool:
        raise PrivateStorageCreationError("DOCUMENT_STORAGE_NOT_PRIVATE")
    target = Path(path)
    if os.name != "nt":
        target.mkdir(mode=0o700, parents=create_parents, exist_ok=not create_only)
        return
    try:
        if create_parents:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _create_private_directory_windows(target, allow_existing=not create_only)
        require_private_directory(target)
    except PrivateStorageError:
        raise
    except OSError:
        raise PrivateStorageCreationError("DOCUMENT_STORAGE_NOT_PRIVATE") from None


def _create_private_directory_windows(path: Path, *, allow_existing: bool = True) -> None:
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    current_sid = _token_user_sid(advapi, kernel, wintypes)
    sid_buffer = ctypes.create_string_buffer(current_sid)
    sid_text = wintypes.LPWSTR()
    descriptor = wintypes.LPVOID()
    convert_sid = advapi.ConvertSidToStringSidW
    convert_sid.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    convert_sid.restype = wintypes.BOOL
    if not convert_sid(sid_buffer, ctypes.byref(sid_text)) or not sid_text:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    try:
        # Protected DACL; the current user owns the directory, and these are
        # the only direct grants. OICI makes newly created descendants inherit
        # the same bounded principal set.
        sid = sid_text.value
        sddl = f"O:{sid}G:SYD:P(A;OICI;GA;;;{sid})(A;OICI;GA;;;SY)(A;OICI;GA;;;BA)"
        convert_sddl = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert_sddl.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.LPVOID),
                                 ctypes.POINTER(wintypes.DWORD)]
        convert_sddl.restype = wintypes.BOOL
        descriptor_size = wintypes.DWORD()
        if not convert_sddl(sddl, 1, ctypes.byref(descriptor),
                            ctypes.byref(descriptor_size)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD),
                        ("security_descriptor", wintypes.LPVOID),
                        ("inherit_handle", wintypes.BOOL)]

        attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES),
                                         descriptor, False)
        create_directory = kernel.CreateDirectoryW
        create_directory.argtypes = [wintypes.LPCWSTR,
                                     ctypes.POINTER(SECURITY_ATTRIBUTES)]
        create_directory.restype = wintypes.BOOL
        if not create_directory(str(path), ctypes.byref(attributes)):
            error = ctypes.get_last_error()
            if error != 183 or not allow_existing:  # Never adopt a collision in create-only mode.
                raise PrivateStorageCreationError("DOCUMENT_STORAGE_NOT_PRIVATE")
    finally:
        local_free = kernel.LocalFree
        local_free.argtypes = [wintypes.LPVOID]
        local_free.restype = wintypes.LPVOID
        if descriptor:
            local_free(descriptor)
        if sid_text:
            local_free(sid_text)


def _require_private_directory_windows(path: str | Path) -> None:
    advapi, kernel, wintypes = _win32()
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    invalid = ctypes.c_void_p(-1).value
    handle = create_file(str(Path(path).absolute()), 0x00020080, 0x7, None, 3,
                         0x00200000 | 0x02000000, None)  # attrs, reparse, backup semantics
    handle_value = getattr(handle, "value", handle)
    if handle_value is None or handle_value == invalid:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    try:
        class ATTRIBUTE_TAG_INFO(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]
        info = ATTRIBUTE_TAG_INFO()
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                             wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        if (not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
                or not (info.attributes & 0x10) or info.attributes & 0x400):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        _check_acl(handle, directory=True)
    finally:
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        close_handle(handle)


def require_private_file_descriptor(descriptor: int) -> None:
    """Check the ACL on the exact already-open regular-file handle."""
    if os.name != "nt":
        return
    try:
        _require_private_file_descriptor_windows(descriptor)
    except PrivateStorageError:
        raise
    except Exception:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE") from None


def require_private_file_path(path: str | Path, *, expected_root: str | Path) -> None:
    """Check a regular file on a no-follow handle confined to its admitted root."""
    if os.name == "nt":
        _require_private_file_path_windows(path, expected_root=expected_root)


def read_private_file_bytes(path: str | Path, *, expected_root: str | Path,
                            max_bytes: int, expected_sha256: str) -> bytes:
    """Return a bounded digest-verified snapshot from one admitted Windows handle."""
    try:
        if (os.name != "nt" or type(max_bytes) is not int or max_bytes < 0
                or not isinstance(expected_sha256, str)
                or len(expected_sha256) != 64
                or any(char not in "0123456789abcdef" for char in expected_sha256)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        content = _read_private_file_windows(
            path, expected_root=expected_root, max_bytes=max_bytes)
        if not hmac.compare_digest(hashlib.sha256(content).hexdigest(), expected_sha256):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        return content
    except PrivateStorageError:
        raise
    except Exception:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE") from None


def _final_child_matches(parent_final: str, component: str, child_final: str) -> bool:
    expected = parent_final.rstrip("\\") + "\\" + component
    return child_final.casefold() == expected.casefold()


def require_private_chromium_log(profile: Path) -> None:
    """Check only the default Chromium diagnostic log on a confined handle."""
    _require_private_file_path_windows(
        profile / "Default" / "chrome_debug.log", expected_root=profile, chromium_log=True)


def _require_private_file_path_windows(path: str | Path, *, expected_root: str | Path,
                                       chromium_log: bool = False) -> None:
    """Verify each path component and the file on no-follow handles."""
    try:
        _, kernel, wintypes = _win32()
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        handle = _open_private_file_path_windows(
            path, expected_root=expected_root, desired_access=0x00020080,
            share_mode=0x7, chromium_log=chromium_log)
        close_handle(handle)
    except PrivateStorageError:
        raise
    except Exception:
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE") from None


def _open_private_file_path_windows(path: str | Path, *, expected_root: str | Path,
                                    desired_access: int, share_mode: int,
                                    chromium_log: bool = False):
    """Open and admit a confined file, returning its still-open verified handle."""
    _, kernel, wintypes = _win32()
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    invalid = ctypes.c_void_p(-1).value
    handles = []
    retained_handle = None

    def open_component(target: Path, *, directory: bool,
                       check_acl: bool = False, access: int = 0x00020080,
                       share: int = 0x7) -> tuple[object, str]:
        flags = 0x00200000 | (0x02000000 if directory else 0)
        handle = create_file(str(target), access, share, None, 3, flags, None)
        handle_value = getattr(handle, "value", handle)
        if handle_value is None or handle_value == invalid:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        handles.append(handle)
        class ATTRIBUTE_TAG_INFO(ctypes.Structure):
            _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]
        info = ATTRIBUTE_TAG_INFO()
        get_info = kernel.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                             wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        if not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        if (bool(info.attributes & 0x10) != directory
                or info.attributes & 0x400):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        get_type = kernel.GetFileType
        get_type.argtypes = [wintypes.HANDLE]
        get_type.restype = wintypes.DWORD
        if get_type(handle) != 1:  # FILE_TYPE_DISK
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        get_final = kernel.GetFinalPathNameByHandleW
        get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                              wintypes.DWORD]
        get_final.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = get_final(handle, buffer, len(buffer), 0x2)
        if length == 0 or length >= len(buffer):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        if check_acl:
            _check_acl(handle, directory=directory, chromium_log=chromium_log)
        return handle, buffer.value.rstrip("\\")

    try:
        target = Path(path).absolute()
        root = Path(expected_root).absolute()
        relative = target.relative_to(root)
        if chromium_log and relative.parts != ("Default", "chrome_debug.log"):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        if (not root.anchor or not relative.parts
                or any(part in ("", ".", "..") for part in relative.parts)):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")

        current = Path(root.anchor)
        _, final_path = open_component(current, directory=True)
        for part in root.parts[1:]:
            current = current / part
            _, child_final = open_component(current, directory=True)
            if not _final_child_matches(final_path, str(part), child_final):
                raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
            final_path = child_final

        trusted_root_final = final_path
        for part in relative.parts[:-1]:
            current = current / part
            _, child_final = open_component(current, directory=True)
            if (not _final_child_matches(final_path, str(part), child_final)
                    or not child_final.casefold().startswith(
                        (trusted_root_final.rstrip("\\") + "\\").casefold())):
                raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
            final_path = child_final

        current = current / relative.parts[-1]
        handle, file_final = open_component(
            current, directory=False, check_acl=True,
            access=desired_access, share=share_mode)
        if (not _final_child_matches(final_path, str(relative.parts[-1]), file_final)
                or not file_final.casefold().startswith(
                    (trusted_root_final.rstrip("\\") + "\\").casefold())):
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        retained_handle = handle
        return handle
    finally:
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        for handle in reversed(handles):
            if handle != retained_handle:
                close_handle(handle)


def _read_private_file_windows(path: str | Path, *, expected_root: str | Path,
                               max_bytes: int) -> bytes:
    _, kernel, wintypes = _win32()
    handle = _open_private_file_path_windows(
        path, expected_root=expected_root,
        desired_access=0x80020080,  # GENERIC_READ | READ_CONTROL | FILE_READ_ATTRIBUTES
        share_mode=0x1,  # allow readers; prevent concurrent write/delete opens
    )
    try:
        size = ctypes.c_longlong()
        get_size = kernel.GetFileSizeEx
        get_size.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
        get_size.restype = wintypes.BOOL
        if not get_size(handle, ctypes.byref(size)) or size.value < 0 or size.value > max_bytes:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        read_file = kernel.ReadFile
        read_file.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        read_file.restype = wintypes.BOOL
        content = bytearray()
        while True:
            remaining = max_bytes - len(content)
            request = min(64 * 1024, remaining + 1)
            buffer = ctypes.create_string_buffer(request)
            received = wintypes.DWORD()
            if not read_file(handle, buffer, request, ctypes.byref(received), None):
                raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
            if received.value == 0:
                break
            if received.value > remaining:
                raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
            content.extend(buffer.raw[:received.value])
        if len(content) != size.value:
            raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
        return bytes(content)
    finally:
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        close_handle(handle)


def _require_private_file_descriptor_windows(descriptor: int) -> None:
    import msvcrt

    _, kernel, wintypes = _win32()
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(descriptor))
    class ATTRIBUTE_TAG_INFO(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]
    info = ATTRIBUTE_TAG_INFO()
    get_info = kernel.GetFileInformationByHandleEx
    get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                         wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    if (not get_info(handle, 9, ctypes.byref(info), ctypes.sizeof(info))
            or info.attributes & (0x10 | 0x400)):
        raise PrivateStorageError("DOCUMENT_STORAGE_NOT_PRIVATE")
    _check_acl(handle, directory=False)


def verify_acl_policy(owner_sid: bytes, trustees: list[tuple[int, int, bytes]], *,
                      current_user_sid: bytes, system_sid: bytes,
                      administrators_sid: bytes, creator_owner_sid: bytes,
                      directory: bool) -> bool:
    """Pure policy oracle shared with synthetic tests; never changes an ACL."""
    allowed = {current_user_sid, system_sid, administrators_sid}
    if not owner_sid or owner_sid not in allowed:
        return False
    user_granted = False
    for ace_type, flags, sid in trustees:
        if ace_type == 1:
            return False
        inherit_only = bool(flags & 0x08)
        if (directory and ace_type == 0 and inherit_only
                and sid == creator_owner_sid and flags & 0x03):
            continue
        if ace_type != 0 or sid not in allowed:
            return False
        if ace_type == 0 and not inherit_only and sid == current_user_sid:
            user_granted = True
    return user_granted
