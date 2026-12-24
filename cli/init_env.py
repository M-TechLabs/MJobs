"""Create only the project's ignored local database secret, without printing it."""
import base64
import os
from pathlib import Path
import secrets
import stat
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
_ENV_ACL_ERROR = (
    "Unable to restrict .env Windows permissions to the current user account; "
    "configuration was not used."
)


class PrivateConfigurationError(OSError):
    """Fixed, value-free configuration permission error safe for CLI output."""


def _windows_current_user_sid(advapi, kernel, wintypes, ctypes):
    token = wintypes.HANDLE()
    open_token = advapi.OpenProcessToken
    open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                           ctypes.POINTER(wintypes.HANDLE)]
    open_token.restype = wintypes.BOOL
    get_process = kernel.GetCurrentProcess
    get_process.restype = wintypes.HANDLE
    if not open_token(get_process(), 0x0008, ctypes.byref(token)):
        raise OSError()
    try:
        get_info = advapi.GetTokenInformation
        get_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        get_info.restype = wintypes.BOOL
        size = wintypes.DWORD()
        get_info(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not size.value:
            raise OSError()
        buffer = ctypes.create_string_buffer(size.value)
        if not get_info(token, 1, buffer, size.value, ctypes.byref(size)):
            raise OSError()

        class TOKEN_USER(ctypes.Structure):
            _fields_ = [("user_sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]

        sid = ctypes.cast(buffer, ctypes.POINTER(TOKEN_USER)).contents.user_sid
        if not sid:
            raise OSError()
        sid_text = wintypes.LPWSTR()
        convert = advapi.ConvertSidToStringSidW
        convert.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        convert.restype = wintypes.BOOL
        if not convert(sid, ctypes.byref(sid_text)) or not sid_text:
            raise OSError()
        try:
            return sid_text.value
        finally:
            local_free = kernel.LocalFree
            local_free.argtypes = [wintypes.LPVOID]
            local_free.restype = wintypes.LPVOID
            local_free(sid_text)
    finally:
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(token)


def _restrict_windows_descriptor(descriptor: int) -> None:
    """Give one open Windows file a protected DACL for the current token user."""
    import ctypes
    from ctypes import wintypes
    import msvcrt

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    reopened_value = None
    descriptor_ptr = None
    try:
        original = msvcrt.get_osfhandle(descriptor)
        invalid = ctypes.c_void_p(-1).value
        if original is None or original == invalid:
            raise OSError()
        reopen = kernel.ReOpenFile
        reopen.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                           wintypes.DWORD]
        reopen.restype = wintypes.HANDLE
        reopened = reopen(wintypes.HANDLE(original),
                          0x00040000 | 0x00020000, 0x00000007, 0)
        reopened_value = getattr(reopened, "value", reopened)
        if reopened_value is None or reopened_value == invalid:
            raise OSError()
        sid = _windows_current_user_sid(advapi, kernel, wintypes, ctypes)
        sddl = f"D:P(A;;FA;;;{sid})"
        convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                            ctypes.POINTER(wintypes.LPVOID),
                            ctypes.POINTER(wintypes.DWORD)]
        convert.restype = wintypes.BOOL
        descriptor_ptr = wintypes.LPVOID()
        descriptor_size = wintypes.DWORD()
        if not convert(sddl, 1, ctypes.byref(descriptor_ptr),
                       ctypes.byref(descriptor_size)):
            raise OSError()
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
            raise OSError()
        set_security = advapi.SetSecurityInfo
        set_security.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
                                 wintypes.LPVOID, wintypes.LPVOID, wintypes.LPVOID,
                                 wintypes.LPVOID]
        set_security.restype = wintypes.DWORD
        if set_security(wintypes.HANDLE(reopened_value), 1,
                        0x00000004 | 0x80000000,
                        None, None, dacl, None) != 0:
            raise OSError()
    finally:
        try:
            local_free = kernel.LocalFree
            local_free.argtypes = [wintypes.LPVOID]
            local_free.restype = wintypes.LPVOID
            if getattr(descriptor_ptr, "value", None):
                local_free(descriptor_ptr)
            if reopened_value is not None:
                close_handle = kernel.CloseHandle
                close_handle.argtypes = [wintypes.HANDLE]
                close_handle.restype = wintypes.BOOL
                close_handle(wintypes.HANDLE(reopened_value))
        except Exception:
            pass


def _restrict_descriptor(descriptor: int) -> None:
    if os.name == "nt":
        try:
            _restrict_windows_descriptor(descriptor)
        except Exception:
            raise PrivateConfigurationError(_ENV_ACL_ERROR) from None
    elif hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o600)


def _restrict_existing_windows(destination: Path) -> None:
    try:
        info = os.lstat(destination)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise PrivateConfigurationError(_ENV_ACL_ERROR)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOINHERIT", 0)
        descriptor = os.open(destination, flags)
        try:
            opened = os.fstat(descriptor)
            if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                    or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or getattr(opened, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
                raise PrivateConfigurationError(_ENV_ACL_ERROR)
            _restrict_descriptor(descriptor)
        finally:
            os.close(descriptor)
    except PrivateConfigurationError:
        raise
    except OSError:
        raise PrivateConfigurationError(_ENV_ACL_ERROR) from None


def initialize(path: Path | None = None, secret_factory=None, encryption_key_factory=None) -> bool:
    """Publish a complete private .env atomically and only if no file exists."""
    destination = Path(path) if path is not None else ROOT / ".env"
    if os.path.lexists(destination):
        if os.name == "nt":
            _restrict_existing_windows(destination)
        return False

    factory = secret_factory or secrets.token_urlsafe
    key_factory = encryption_key_factory or secrets.token_bytes
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{destination.name}.init-", suffix=".tmp", dir=destination.parent
    )
    temporary = Path(temporary_name)
    try:
        _restrict_descriptor(descriptor)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            descriptor = -1
            key = key_factory(32)
            if not isinstance(key, bytes) or len(key) != 32:
                raise ValueError("Credential encryption key generator returned invalid key material")
            stream.write("POSTGRES_PASSWORD=" + factory(32) + "\n")
            stream.write("MJOBS_CREDENTIAL_ENCRYPTION_KEY=" +
                         base64.urlsafe_b64encode(key).decode("ascii") + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            # A same-directory hard link is atomic create-if-absent: unlike replace,
            # it cannot overwrite configuration installed by a concurrent writer.
            os.link(temporary, destination)
        except FileExistsError:
            return False
        return True
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def main() -> int:
    try:
        created = initialize()
    except PrivateConfigurationError as error:
        print(str(error), file=sys.stderr)
        return 2
    if created:
        print("Created project-local ignored .env")
    else:
        print("Existing .env preserved")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
