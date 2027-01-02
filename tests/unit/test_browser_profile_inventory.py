"""Synthetic profile refusal must precede even selection and lock creation."""
import ctypes
import hashlib
import os
import stat
from unittest.mock import patch

import pytest

from services.applications.browser_mcp_runtime import PlaywrightFixtureSession
from services.applications.browser_profile_acl import (
    LOCK_NAME,
    SESSION_NAME,
    session_blocked,
)
from services.applications.browser_profiles import (
    BrowserProfileUnsafe,
    begin_owned_browser_session,
    browser_profile_path,
)
from services.documents.private_storage import (
    PrivateStorageError,
    create_private_directory,
    require_private_file_path,
)


def _security(path, info):
    if os.name != "nt":
        return info.st_uid, info.st_gid, info.st_mode
    # Read owner, group and DACL on the link itself, never on its target.
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_handle = kernel.CreateFileW
    open_handle.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    open_handle.restype = w.HANDLE
    handle = open_handle(str(path), 0x20000, 7, None, 3, 0x02200000, None)
    assert handle != ctypes.c_void_p(-1).value
    try:
        read = ctypes.WinDLL("advapi32").GetKernelObjectSecurity
        read.argtypes = [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD)]
        data = ctypes.create_string_buffer(65536)
        size = w.DWORD()
        assert read(handle, 7, data, len(data), ctypes.byref(size))
        return data.raw[:size.value]
    finally:
        kernel.CloseHandle(w.HANDLE(handle))


def _snapshot(root):
    result = {}

    def visit(path):
        info = path.lstat()
        attributes = getattr(info, "st_file_attributes", 0)
        link = stat.S_ISLNK(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        payload = None
        if link:
            payload = os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            payload = hashlib.sha256(path.read_bytes()).digest()
        elif stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visit(child)
        result[path.relative_to(root)] = (
            info.st_ino, info.st_mode, info.st_nlink, info.st_mtime_ns, attributes,
            getattr(info, "st_reparse_tag", 0), _security(path, info), payload,
        )

    visit(root)
    return result


def _refused(root, profile):
    before = _snapshot(root)
    with patch("playwright.sync_api.sync_playwright") as driver:
        for initialize in (False, True):
            with pytest.raises(BrowserProfileUnsafe, match="^BROWSER_PROFILE_UNSAFE$"):
                browser_profile_path(root, initialize=initialize)
        with pytest.raises(BrowserProfileUnsafe, match="^BROWSER_PROFILE_UNSAFE$"):
            begin_owned_browser_session(profile)
        with pytest.raises(ValueError, match="^BROWSER_MCP_PROFILE_UNAVAILABLE$"):
            PlaywrightFixtureSession(application_root=root)
        driver.assert_not_called()
    assert _snapshot(root) == before


@pytest.mark.parametrize("relative", [
    "Cookies", "old.sqlite", "Profile 01/", "Profile 1 copy/", "Extensions/",
    "Default/Network/Cookies.bak", "Default/Cache/Cache_Data/unknown",
    "Profile 2/Preferences", "Default/Local Storage/leveldb/extra",
    "Default/Network/Cookies/", "Default/Network", "Default/History-wal/",
    "chrome_debug.log", "Default/chrome_debug.log.bak", "Profile 2/chrome_debug.log",
    "Default/chrome_debug.log/", "Default/Network/chrome_debug.log",
])
def test_unpinned_legacy_inventory_is_untouched(tmp_path, relative):
    profile = tmp_path / "browser-profile"
    create_private_directory(profile)
    target = profile / relative
    for parent in reversed(target.parents):
        if profile in parent.parents:
            parent.mkdir(mode=0o700)
    if relative.endswith("/"):
        target.mkdir(mode=0o700)
    else:
        target.write_bytes(b"synthetic private data")
    _refused(tmp_path, profile)


@pytest.mark.parametrize("kind", ["directory", "sibling", "hardlink", "symlink", "junction"])
def test_pinned_named_profile_refuses_aliases_and_unknown_siblings(tmp_path, kind):
    with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "review"}):
        profile = browser_profile_path(tmp_path, initialize=True)
    outside = tmp_path / "synthetic-outside"
    create_private_directory(outside)
    sentinel = outside / "Cookies"
    sentinel.write_bytes(b"synthetic only")
    if kind == "directory":
        (profile / "Unexpected").mkdir(mode=0o700)
    elif kind == "sibling":
        (profile.parent / "old-profile").mkdir(mode=0o700)
    elif kind == "hardlink":
        (profile / "Default").mkdir(mode=0o700, exist_ok=True)
        (profile / "Default/History").hardlink_to(sentinel)
    elif kind == "junction":
        if os.name != "nt":
            pytest.skip("Windows junction")
        import _winapi
        _winapi.CreateJunction(str(outside), str(profile / "Profile 2"))
    else:
        try:
            (profile / "Profile 2").symlink_to(outside, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            pytest.skip("symlink privilege unavailable")
    _refused(tmp_path, profile)


def test_container_label_uses_outer_lock_and_readmits_after_clean_end(tmp_path):
    with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "browser-profile"}):
        profile = browser_profile_path(tmp_path, initialize=True)
    outer = tmp_path / "browser-profile"
    assert profile == outer / "browser-profile"
    session = begin_owned_browser_session(profile)
    try:
        assert session_blocked(outer)
        assert (outer / SESSION_NAME).is_file()
        assert not (profile / SESSION_NAME).exists()
    finally:
        assert session.end()
    assert (outer / LOCK_NAME).is_file()
    assert not (profile / LOCK_NAME).exists()
    for initialize in (False, True):
        assert browser_profile_path(tmp_path, initialize=initialize) == profile
    assert begin_owned_browser_session(profile).end()


def test_container_label_cannot_bypass_unknown_sibling_on_direct_begin(tmp_path):
    with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "browser-profile"}):
        profile = browser_profile_path(tmp_path, initialize=True)
    sibling = profile.parent / "unknown.sqlite"
    sibling.touch(mode=0o600)
    sibling.write_bytes(b"synthetic legacy data")
    _refused(tmp_path, profile)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL fixture")
def test_recognised_cache_file_with_broad_grant_is_never_repaired(tmp_path):
    from tests.unit.test_manual_auth_path_security import _create_broad_synthetic_cookie

    profile = browser_profile_path(tmp_path, initialize=True)
    block = profile / "Default/GPUCache"
    create_private_directory(block)
    _create_broad_synthetic_cookie(block / "index")
    _refused(tmp_path, profile)


_DENY_EXECUTE = "(D;;0x20;;;WD)"


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL fixture")
def test_chromium_log_restriction_is_preserved_and_specific_to_the_profile_gate(tmp_path):
    from tests.unit.test_manual_auth_path_security import _create_synthetic_profile_file

    profile = browser_profile_path(tmp_path, initialize=True)
    log = profile / "Default/chrome_debug.log"
    _create_synthetic_profile_file(log, deny=_DENY_EXECUTE)
    before = _snapshot(tmp_path)
    with pytest.raises(PrivateStorageError):
        require_private_file_path(log, expected_root=profile)
    assert browser_profile_path(tmp_path) == profile
    assert browser_profile_path(tmp_path, initialize=True) == profile
    assert _snapshot(tmp_path) == before


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL fixture")
@pytest.mark.parametrize(("name", "deny", "extra_grant"), [
    ("Cookies", _DENY_EXECUTE, ""),
    ("chrome_debug.log", _DENY_EXECUTE, "(A;;GR;;;BU)"),
    ("chrome_debug.log", "(D;;0x20;;;BU)", ""),
    ("chrome_debug.log", "(D;;0x40;;;WD)", ""),
    ("chrome_debug.log", _DENY_EXECUTE * 2, ""),
    ("chrome_debug.log", "", "(A;;0x20;;;WD)"),
])
def test_log_rule_never_admits_other_denials_or_broad_grants(tmp_path, name, deny, extra_grant):
    from tests.unit.test_manual_auth_path_security import _create_synthetic_profile_file

    profile = browser_profile_path(tmp_path, initialize=True)
    _create_synthetic_profile_file(profile / "Default" / name, deny=deny, extra_grant=extra_grant)
    _refused(tmp_path, profile)


def test_known_private_stores_and_caches_admit_without_reading_content(tmp_path):
    profile = tmp_path / "browser-profile"
    create_private_directory(profile)
    for name in ("Default", "Default/Network", "Default/Cache", "Default/Cache/Cache_Data",
                 "Profile 1", "Profile 1/Network"):
        create_private_directory(profile / name)
    for name in ("Default/Network/Cookies", "Default/Cache/Cache_Data/index", "Profile 1/History-wal",
                 "Profile 1/Network/Cookies-journal", "Default/Login Data"):
        (profile / name).touch(mode=0o600)
        (profile / name).write_bytes(b"fixture")
    before = _snapshot(tmp_path)
    with patch("builtins.open", side_effect=AssertionError), patch("os.open", side_effect=AssertionError):
        assert browser_profile_path(tmp_path) == profile
    assert _snapshot(tmp_path) == before
    assert browser_profile_path(tmp_path, initialize=True) == profile
