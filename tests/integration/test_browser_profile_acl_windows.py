"""Windows: owned-session capability-ACE attribution on real ACLs and real Chromium.

Every profile lives in a new temporary directory. Nothing touches a real user
profile or personal data, and nothing requires the network.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from services.applications.browser_profile_acl import begin_session, pending_restore
from services.applications.browser_profile_acl import recover_pending_restore
from services.applications.browser_profiles import (
    BrowserProfileUnsafe, HEADLESS_PROFILE_ARGS, begin_owned_browser_session, browser_profile_path,
)

CAPABILITY = "S-1-15-3-1024-395641907-2340533657-1796656376-1949871151-3167452726-3934347287-2361051074-3061173417"
# BUILTIN\Users: a resolvable non-capability trustee that the gate refuses.
UNEXPECTED = "S-1-5-32-545"
COOKIE_URL = "https://example.invalid/"


def _icacls(path, *args):
    return subprocess.run(["icacls", str(path), *args], capture_output=True, text=True, check=True)


def _dacl_text(path):
    return _icacls(path).stdout


def _ace_lines(path):
    """Trustee entries only. icacls prints the first trustee after the path on the
    path line itself, and later trustees on indented lines; the summary is dropped."""
    lines = _dacl_text(path).splitlines()
    entries = []
    for index, line in enumerate(lines):
        if index == 0:
            line = line.split(str(path), 1)[-1]
        elif not line.startswith(" "):
            continue
        if ":(" in line:
            entries.append(line.strip())
    return frozenset(entries)


def _owned_launch(profile, *, add_cookie):
    """One owned session: begin, launch, read or add a cookie, close, end."""
    from playwright.sync_api import sync_playwright

    session = begin_owned_browser_session(profile)
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=True, args=HEADLESS_PROFILE_ARGS)
            try:
                existing = [item["name"] for item in context.cookies(COOKIE_URL)]
                if add_cookie and "probe" not in existing:
                    context.add_cookies([{"name": "probe", "value": "1", "url": COOKIE_URL,
                                          "expires": time.time() + 3600}])
            finally:
                context.close()
    except BaseException:
        session.abandon()
        raise
    # Precondition: Chromium wrote the capability ACE before the session ended.
    assert CAPABILITY in _dacl_text(profile / "Default" / "Network"), "Chromium ACE not observed"
    assert session.end(), "owned session end must succeed on a real profile"
    return existing


@unittest.skipUnless(os.name == "nt", "Windows DACL behaviour")
class CapabilityAttributionWindowsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "app"
        self.root.mkdir()

    def _network(self, profile):
        return profile / "Default" / "Network"

    def test_preexisting_capability_ace_is_preserved_and_only_new_ones_are_removed(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        (network / "Cookies").write_bytes(b"x")
        # Present before the session begins: must survive it.
        _icacls(network, "/grant", f"*{CAPABILITY}:(OI)(CI)R", "/C", "/Q")
        session = begin_session(profile, profile)
        # Added during the session on a file that did not exist at baseline. Its
        # inherited Read copy is derived from the pre-existing grant and stays.
        journal = network / "Cookies-journal"
        journal.write_bytes(b"j")
        _icacls(journal, "/grant", f"*{CAPABILITY}:M", "/C", "/Q")
        self.assertTrue(session.end())
        self.assertIn(CAPABILITY, _dacl_text(network))
        journal_lines = [line for line in _ace_lines(journal) if CAPABILITY in line]
        self.assertEqual(len(journal_lines), 1)
        self.assertNotIn("(M)", journal_lines[0])

    def test_session_keeps_non_capability_trustee_lines_identical(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        cookies = network / "Cookies"
        cookies.write_bytes(b"x")
        _icacls(network, "/grant", f"*{UNEXPECTED}:(OI)(CI)R", "/C", "/Q")
        session = begin_session(profile, profile)
        _icacls(network, "/grant", f"*{CAPABILITY}:(OI)(CI)M", "/C", "/Q")
        _icacls(cookies, "/grant", f"*{CAPABILITY}:M", "/C", "/Q")
        before_network = _ace_lines(network)
        self.assertTrue(session.end())
        self.assertNotIn(CAPABILITY, _dacl_text(network))
        self.assertNotIn(CAPABILITY, _dacl_text(cookies))
        self.assertEqual(_ace_lines(network),
                         frozenset(line for line in before_network if CAPABILITY not in line))

    def test_unexpected_non_capability_trustee_still_fails_the_gate(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        (network / "Cookies").write_bytes(b"x")
        _icacls(network, "/grant", f"*{UNEXPECTED}:(OI)(CI)R", "/C", "/Q")
        session = begin_session(profile, profile)
        self.assertTrue(session.end())
        with self.assertRaises(BrowserProfileUnsafe):
            browser_profile_path(self.root)

    def test_failed_removal_on_real_acl_keeps_the_gate_closed(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        (network / "Cookies").write_bytes(b"x")
        session = begin_owned_browser_session(profile)
        _icacls(network, "/grant", f"*{CAPABILITY}:(OI)(CI)M", "/C", "/Q")
        with patch("services.applications.browser_profile_acl._Win32DaclStore.rewrite",
                   side_effect=OSError("denied")):
            self.assertFalse(session.end())
        self.assertTrue(pending_restore(profile))
        with self.assertRaises(BrowserProfileUnsafe):
            browser_profile_path(self.root, initialize=True)

    def test_chromium_round_trip_attributes_and_restores_each_session(self):
        profile = browser_profile_path(self.root, initialize=True)
        self.assertEqual(_owned_launch_cookies(profile, add_cookie=True), [])
        # The owned session removed the ACE Chromium added, so the gate passes.
        self.assertNotIn(CAPABILITY, _dacl_text(self._network(profile)))
        self.assertEqual(browser_profile_path(self.root), profile)
        self.assertIn("probe", _owned_launch_cookies(profile, add_cookie=False))
        self.assertNotIn(CAPABILITY, _dacl_text(self._network(profile)))
        self.assertEqual(browser_profile_path(self.root, initialize=True), profile)

    def test_named_review_profile_follows_the_same_round_trip(self):
        with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "review"}):
            profile = browser_profile_path(self.root, initialize=True)
        self.assertEqual(profile.name, "review")
        self.assertEqual(_owned_launch_cookies(profile, add_cookie=True), [])
        self.assertEqual(browser_profile_path(self.root), profile)
        self.assertIn("probe", _owned_launch_cookies(profile, add_cookie=False))
        self.assertEqual(browser_profile_path(self.root), profile)

    def test_operator_recovery_on_real_acls_clears_only_after_verified_clean(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        (network / "Cookies").write_bytes(b"x")
        session = begin_owned_browser_session(profile)
        _icacls(network, "/grant", f"*{CAPABILITY}:(OI)(CI)M", "/C", "/Q")
        with patch("services.applications.browser_profile_acl._Win32DaclStore.rewrite",
                   side_effect=OSError("denied")):
            self.assertFalse(session.end())
        self.assertTrue(pending_restore(profile))
        # Foreign capability ACE still present: recovery refuses, gate stays closed.
        self.assertFalse(recover_pending_restore(profile))
        with self.assertRaises(BrowserProfileUnsafe):
            browser_profile_path(self.root, initialize=True)
        # An operator removes the ACE by hand, then recovery verifies clean.
        _icacls(network, "/remove:g", f"*{CAPABILITY}", "/C", "/Q")
        _icacls(network / "Cookies", "/remove:g", f"*{CAPABILITY}", "/C", "/Q")
        self.assertTrue(recover_pending_restore(profile))
        self.assertEqual(browser_profile_path(self.root, initialize=True), profile)


def _owned_launch_cookies(profile, *, add_cookie):
    return _owned_launch(profile, add_cookie=add_cookie)


if __name__ == "__main__":
    unittest.main()
