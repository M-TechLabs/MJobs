"""Windows: capability-ACE restore on real ACLs and real Chromium scratch profiles.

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

from services.applications.browser_profile_acl import restore_cookie_store_acls
from services.applications.browser_profiles import BrowserProfileUnsafe, browser_profile_path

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
    text = _dacl_text(path)
    lines = text.splitlines()
    entries = []
    for index, line in enumerate(lines):
        if index == 0:
            line = line.split(str(path), 1)[-1]
        elif not line.startswith(" "):
            continue
        if ":(" in line:
            entries.append(line.strip())
    return frozenset(entries)


def _launch_probe_cookie(profile, *, add_cookie):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile), headless=True, args=["--disable-gpu"])
        try:
            existing = [item["name"] for item in context.cookies(COOKIE_URL)]
            if add_cookie and "probe" not in existing:
                context.add_cookies([{"name": "probe", "value": "1", "url": COOKIE_URL,
                                      "expires": time.time() + 3600}])
        finally:
            context.close()
    return existing


@unittest.skipUnless(os.name == "nt", "Windows DACL behaviour")
class CapabilityAclRestoreWindowsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "app"
        self.root.mkdir()

    def _network(self, profile):
        return profile / "Default" / "Network"

    def test_restore_removes_only_the_capability_ace_and_keeps_other_trustees(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        cookies = network / "Cookies"
        cookies.write_bytes(b"x")
        _icacls(network, "/grant", f"*{CAPABILITY}:(OI)(CI)M", "/C", "/Q")
        _icacls(network, "/grant", f"*{UNEXPECTED}:(OI)(CI)R", "/C", "/Q")
        _icacls(cookies, "/grant", f"*{CAPABILITY}:M", "/C", "/Q")
        self.assertIn(CAPABILITY, _dacl_text(network))
        self.assertIn(CAPABILITY, _dacl_text(cookies))

        before_network = _ace_lines(network)
        before_cookies = _ace_lines(cookies)

        self.assertTrue(restore_cookie_store_acls(profile))

        self.assertNotIn(CAPABILITY, _dacl_text(network))
        self.assertNotIn(CAPABILITY, _dacl_text(cookies))
        # Every non-capability trustee line is byte-identical after the restore.
        self.assertEqual(_ace_lines(network),
                         frozenset(l for l in before_network if CAPABILITY not in l))
        self.assertEqual(_ace_lines(cookies),
                         frozenset(l for l in before_cookies if CAPABILITY not in l))

    def test_unexpected_non_capability_trustee_still_fails_the_gate(self):
        profile = browser_profile_path(self.root, initialize=True)
        network = self._network(profile)
        network.mkdir(parents=True, exist_ok=True)
        (network / "Cookies").write_bytes(b"x")
        _icacls(network, "/grant", f"*{UNEXPECTED}:(OI)(CI)R", "/C", "/Q")

        before = _ace_lines(network)
        self.assertTrue(restore_cookie_store_acls(profile))
        # The unexpected trustee is not a capability SID, so it is not removed.
        self.assertEqual(_ace_lines(network), before)
        with self.assertRaises(BrowserProfileUnsafe):
            browser_profile_path(self.root)

    def test_chromium_round_trip_restore_reuse_and_restore_again(self):
        profile = browser_profile_path(self.root, initialize=True)
        self.assertEqual(_launch_probe_cookie(profile, add_cookie=True), [])
        # Precondition: Chromium itself wrote the capability ACE and the gate refuses.
        self.assertIn(CAPABILITY, _dacl_text(self._network(profile)))
        with self.assertRaises(BrowserProfileUnsafe):
            browser_profile_path(self.root)
        self.assertTrue(restore_cookie_store_acls(profile))
        self.assertEqual(browser_profile_path(self.root), profile)

        self.assertIn("probe", _launch_probe_cookie(profile, add_cookie=False))
        # Chromium re-adds the ACE on relaunch, so the gate refuses until restored.
        self.assertIn(CAPABILITY, _dacl_text(self._network(profile)))
        self.assertTrue(restore_cookie_store_acls(profile))
        self.assertEqual(browser_profile_path(self.root), profile)
        self.assertNotIn(CAPABILITY, _dacl_text(self._network(profile)))

    def test_named_review_profile_follows_the_same_round_trip(self):
        with patch.dict(os.environ, {"MJOBS_BROWSER_PROFILE": "review"}):
            profile = browser_profile_path(self.root, initialize=True)
        self.assertEqual(profile.name, "review")
        self.assertEqual(_launch_probe_cookie(profile, add_cookie=True), [])
        self.assertTrue(restore_cookie_store_acls(profile))
        self.assertEqual(browser_profile_path(self.root), profile)
        self.assertIn("probe", _launch_probe_cookie(profile, add_cookie=False))
        self.assertTrue(restore_cookie_store_acls(profile))
        self.assertEqual(browser_profile_path(self.root), profile)


if __name__ == "__main__":
    unittest.main()
