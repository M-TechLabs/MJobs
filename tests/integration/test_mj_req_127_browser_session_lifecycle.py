"""Real Chromium: a saved session cookie is created, rotated, deleted and reopened.

Each step is one owned session in a new temporary application root, followed by
the same reuse gate production applies. No page is loaded and no network is used.
"""
import logging
import os
import stat
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from services.applications.browser_profile_acl import pending_restore
from services.applications.browser_profiles import (
    begin_owned_browser_session,
    browser_profile_path,
)
from services.documents.private_storage import create_private_directory
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory

_ORIGIN = "https://example.invalid/"
_FIRST = "synthetic-mj127-session-first-6c1e"
_ROTATED = "synthetic-mj127-session-rotated-b240"
_OFFLINE = ["--host-resolver-rules=MAP * ~NOTFOUND", "--disable-background-networking"]


def _cookie(value):
    return {"name": "mj127", "value": value, "url": _ORIGIN, "expires": time.time() + 3600}


def _owned_session(root, mutate):
    """Return the session cookie values seen on open, then apply one change."""
    profile = browser_profile_path(root, initialize=True)
    session = begin_owned_browser_session(profile)
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True, args=_OFFLINE)
            try:
                seen = [item["value"] for item in context.cookies(_ORIGIN)]
                mutate(context)
            finally:
                context.close()
    except BaseException:
        session.abandon()
        raise
    assert session.end(), "owned session end failed"
    assert not pending_restore(root / "browser-profile")
    assert browser_profile_path(root) == profile, "saved profile was not readmitted"
    return seen


@pytest.mark.parametrize("label", ["default", "review"])
def test_session_credential_lifecycle_stays_private_and_unlogged(label, monkeypatch, caplog):
    monkeypatch.setenv("MJOBS_BROWSER_PROFILE", label)
    temporary = PrivateTemporaryDirectory(prefix="mjobs-mj127-session-")
    try:
        root = Path(temporary.name) / "app"
        create_private_directory(root)
        caplog.set_level(logging.DEBUG)

        assert _owned_session(root, lambda c: c.add_cookies([_cookie(_FIRST)])) == []
        assert _owned_session(root, lambda c: c.add_cookies([_cookie(_ROTATED)])) == [_FIRST]
        assert _owned_session(root, lambda c: c.clear_cookies()) == [_ROTATED]
        assert _owned_session(root, lambda c: None) == []

        session_root = root / "browser-profile"
        if os.name == "posix":
            for directory in {session_root, browser_profile_path(root)}:
                assert stat.S_IMODE(directory.lstat().st_mode) & 0o077 == 0
        outside = [path for path in root.rglob("*")
                   if path.is_file() and session_root not in path.parents]
        assert outside, "expected the pinned selection manifest"
        records = "\n".join(logging.Formatter().format(item) for item in caplog.records)
        for value in (_FIRST, _ROTATED):
            assert value not in records
            assert all(value.encode() not in path.read_bytes() for path in outside)
    finally:
        temporary.cleanup()
