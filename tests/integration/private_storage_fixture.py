"""Disposable document-storage roots with creation-time Windows DACLs."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import shutil
import tempfile
import uuid

from services.documents.private_storage import create_private_directory


class PrivateTemporaryDirectory:
    """Create a new temp directory with a restrictive DACL on Windows."""

    def __init__(self, *, prefix: str, broad_users_read: bool = False):
        if os.name != "nt":
            self._temporary = tempfile.TemporaryDirectory(prefix=prefix)
            self.name = self._temporary.name
            return
        self._temporary = None
        self._basename = f"{prefix}{uuid.uuid4().hex}"
        self.name = str(Path(tempfile.gettempdir()) / self._basename)
        if broad_users_read:
            _create_windows_directory(self.name, broad_users_read=True)
        else:
            create_private_directory(self.name)

    def cleanup(self) -> None:
        if self._temporary is not None:
            self._temporary.cleanup()
        else:
            path = Path(self.name)
            if (path.parent.resolve() != Path(tempfile.gettempdir()).resolve()
                    or path.name != self._basename or path.is_symlink()):
                raise RuntimeError("private fixture cleanup refused")
            shutil.rmtree(path)


def _create_windows_directory(path: str, *, broad_users_read: bool) -> None:
    """Pass an explicit DACL to CreateDirectory; never change an existing ACL."""
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_token = advapi.OpenProcessToken
    open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                           ctypes.POINTER(wintypes.HANDLE)]
    open_token.restype = wintypes.BOOL
    get_process = kernel.GetCurrentProcess
    get_process.restype = wintypes.HANDLE
    token = wintypes.HANDLE()
    if not open_token(get_process(), 0x0008, ctypes.byref(token)):
        raise RuntimeError("private fixture token unavailable")
    sid_text = wintypes.LPWSTR()
    descriptor = wintypes.LPVOID()
    try:
        get_information = advapi.GetTokenInformation
        get_information.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        get_information.restype = wintypes.BOOL
        needed = wintypes.DWORD()
        get_information(token, 1, None, 0, ctypes.byref(needed))
        if not 8 <= needed.value <= 1024 * 1024:
            raise RuntimeError("private fixture token unavailable")
        token_capacity = needed.value
        token_buffer = ctypes.create_string_buffer(token_capacity)
        if not get_information(token, 1, token_buffer, token_capacity, ctypes.byref(needed)):
            raise RuntimeError("private fixture token unavailable")
        token_length = needed.value
        if not 8 <= token_length <= token_capacity:
            raise RuntimeError("private fixture token unavailable")

        class TOKEN_USER(ctypes.Structure):
            _fields_ = [("sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]

        user_sid = ctypes.cast(token_buffer, ctypes.POINTER(TOKEN_USER)).contents.sid
        if not user_sid:
            raise RuntimeError("private fixture token unavailable")
        buffer_start = ctypes.addressof(token_buffer)
        sid_start = ctypes.cast(user_sid, ctypes.c_void_p).value
        if sid_start is None or not buffer_start <= sid_start <= buffer_start + token_length - 8:
            raise RuntimeError("private fixture token unavailable")
        sid_header = ctypes.string_at(sid_start, 8)
        sid_length = 8 + 4 * sid_header[1]
        if sid_header[0] != 1 or sid_header[1] > 15 or sid_start + sid_length > buffer_start + token_length:
            raise RuntimeError("private fixture token unavailable")
        sid_to_text = advapi.ConvertSidToStringSidW
        sid_to_text.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        sid_to_text.restype = wintypes.BOOL
        if not sid_to_text(user_sid, ctypes.byref(sid_text)) or not sid_text:
            raise RuntimeError("private fixture token unavailable")
        user = sid_text.value
        users_ace = "(A;OICI;GR;;;BU)" if broad_users_read else ""
        sddl = f"O:{user}G:SYD:P(A;OICI;GA;;;{user})(A;OICI;GA;;;SY)(A;OICI;GA;;;BA){users_ace}"
        convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                            ctypes.POINTER(wintypes.LPVOID),
                            ctypes.POINTER(wintypes.DWORD)]
        convert.restype = wintypes.BOOL
        descriptor_size = wintypes.DWORD()
        if not convert(sddl, 1, ctypes.byref(descriptor), ctypes.byref(descriptor_size)):
            raise RuntimeError("private fixture ACL unavailable")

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
        if not create_directory(path, ctypes.byref(attributes)):
            raise RuntimeError("private fixture directory unavailable")
    finally:
        local_free = kernel.LocalFree
        local_free.argtypes = [wintypes.LPVOID]
        local_free.restype = wintypes.LPVOID
        if descriptor:
            local_free(descriptor)
        if sid_text:
            local_free(sid_text)
        close_handle = kernel.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        close_handle(token)
