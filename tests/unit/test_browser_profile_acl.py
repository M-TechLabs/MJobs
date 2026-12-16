"""Capability-ACE restore for saved browser profiles, tested with a fake DACL layer.

No real ACL is read or written here. Real-Chromium and real-ACL behaviour lives
in tests/integration/test_browser_profile_acl_windows.py.
"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from services.applications import browser_profile_acl as acl
from services.applications.browser_profile_acl import (
    AclEntry, BrowserProfileACLError, cookie_store_objects, restore_cookie_store_acls,
    select_removals,
)

CAPABILITY = "S-1-15-3-1024-395641907-2340533657-1796656376-1949871151-3167452726-3934347287-2361051074-3061173417"
OWNER = "S-1-5-21-1-2-3-1001"
SYSTEM = "S-1-5-18"
USERS = "S-1-5-32-545"
APP_PACKAGE = "S-1-15-2-1-2-3-4-5-6-7-8"


class FakeDaclStore:
    """Records rewrites; applies the selector to in-memory ACE lists."""

    def __init__(self, dacls, *, fail_on=()):
        self.dacls = {Path(path): numbered(*entries) for path, entries in dacls.items()}
        self.calls = []
        self.fail_on = set(Path(item) for item in fail_on)

    def rewrite(self, path, select):
        path = Path(path)
        self.calls.append(path)
        if path in self.fail_on:
            raise BrowserProfileACLError()
        entries = self.dacls[path]
        drop = select(entries)
        kept = [entry for entry in entries if entry.index not in drop]
        self.dacls[path] = [AclEntry(i, e.ace_type, e.sid) for i, e in enumerate(kept)]
        return len(drop)


def allow(sid, index=0):
    return AclEntry(index=index, ace_type=0, sid=sid)


def deny(sid, index=0):
    return AclEntry(index=index, ace_type=1, sid=sid)


def numbered(*entries):
    return [AclEntry(i, e.ace_type, e.sid) for i, e in enumerate(entries)]


class SelectionRuleTests(unittest.TestCase):
    def test_only_allow_aces_for_capability_sids_are_selected(self):
        entries = numbered(
            allow(OWNER), allow(CAPABILITY), allow(SYSTEM), deny(CAPABILITY),
            allow(USERS), allow(APP_PACKAGE), allow("S-1-15-3"), allow(CAPABILITY + "-9"),
        )
        self.assertEqual(select_removals(entries), frozenset({1, 7}))

    def test_other_trustees_and_deny_aces_are_never_selected(self):
        entries = numbered(allow(OWNER), allow(USERS), deny(CAPABILITY), allow(SYSTEM))
        self.assertEqual(select_removals(entries), frozenset())

    def test_empty_dacl_selects_nothing(self):
        self.assertEqual(select_removals([]), frozenset())


class ScopeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.profile = Path(self.temporary.name) / "browser-profile"

    def make(self, *relative_paths, directories=()):
        for name in directories:
            (self.profile / name).mkdir(parents=True, exist_ok=True)
        for name in relative_paths:
            path = self.profile / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")

    def test_objects_are_the_network_directory_and_its_immediate_files_only(self):
        self.make(
            "Default/Network/Cookies", "Default/Network/Cookies-journal",
            "Default/Network/NetworkDataMigrated",
            "Default/Network/sub/deep.bin",
            "Default/blob_storage/secret.bin",
            "Default/Preferences",
            directories=("Default/Network/sub",),
        )
        objects = cookie_store_objects(self.profile)
        names = sorted(path.relative_to(self.profile).as_posix() for path in objects)
        self.assertEqual(names, [
            "Default/Network",
            "Default/Network/Cookies",
            "Default/Network/Cookies-journal",
            "Default/Network/NetworkDataMigrated",
        ])

    def test_missing_network_directory_has_nothing_to_restore(self):
        self.assertEqual(cookie_store_objects(self.profile), ())

    def test_restore_never_visits_blob_storage_or_other_profile_trees(self):
        self.make("Default/Network/Cookies", "Default/blob_storage/a.bin",
                  "Default/Network/sub/b.bin", directories=("Default/Network/sub",))
        store = FakeDaclStore({})
        store.dacls = {p: [allow(CAPABILITY)] for p in cookie_store_objects(self.profile)}
        self.assertTrue(restore_cookie_store_acls(self.profile, store=store))
        visited = {p.relative_to(self.profile).as_posix() for p in store.calls}
        self.assertEqual(visited, {"Default/Network", "Default/Network/Cookies"})

    def test_named_review_profile_uses_the_same_exact_scope(self):
        named = self.profile / "review"
        self.make("review/Default/Network/Cookies", "review/Default/blob_storage/a.bin",
                  "Default/Network/Cookies")
        store = FakeDaclStore({})
        store.dacls = {p: [allow(CAPABILITY)] for p in cookie_store_objects(named)}
        self.assertTrue(restore_cookie_store_acls(named, store=store))
        visited = {p.relative_to(named).as_posix() for p in store.calls}
        self.assertEqual(visited, {"Default/Network", "Default/Network/Cookies"})

    def test_symlinked_entry_inside_network_refuses(self):
        self.make("Default/Network/Cookies")
        target = Path(self.temporary.name) / "outside.bin"
        target.write_bytes(b"x")
        link = self.profile / "Default" / "Network" / "link"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(BrowserProfileACLError):
            cookie_store_objects(self.profile)
        self.assertFalse(restore_cookie_store_acls(self.profile, store=FakeDaclStore({})))


class RestoreWithFakeLayerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.profile = Path(self.temporary.name) / "browser-profile"
        network = self.profile / "Default" / "Network"
        network.mkdir(parents=True)
        self.network = network
        self.cookies = network / "Cookies"
        self.cookies.write_bytes(b"x")

    def test_only_the_capability_allow_ace_is_removed_and_other_trustees_are_untouched(self):
        store = FakeDaclStore({
            self.network: [allow(OWNER), allow(CAPABILITY), allow(SYSTEM), deny(USERS), allow(USERS)],
            self.cookies: [allow(OWNER), allow(CAPABILITY), allow(SYSTEM)],
        })
        self.assertTrue(restore_cookie_store_acls(self.profile, store=store))
        self.assertEqual([(e.ace_type, e.sid) for e in store.dacls[self.network]],
                         [(0, OWNER), (0, SYSTEM), (1, USERS), (0, USERS)])
        self.assertEqual([(e.ace_type, e.sid) for e in store.dacls[self.cookies]],
                         [(0, OWNER), (0, SYSTEM)])

    def test_unexpected_non_capability_trustee_is_left_in_place(self):
        store = FakeDaclStore({
            self.network: [allow(OWNER), allow(USERS), allow(CAPABILITY)],
            self.cookies: [allow(OWNER), allow(USERS)],
        })
        self.assertTrue(restore_cookie_store_acls(self.profile, store=store))
        self.assertIn(USERS, [e.sid for e in store.dacls[self.network]])
        self.assertIn(USERS, [e.sid for e in store.dacls[self.cookies]])

    def test_a_failed_removal_returns_false_and_is_not_reported_as_safe(self):
        store = FakeDaclStore(
            {self.network: [allow(CAPABILITY)], self.cookies: [allow(CAPABILITY)]},
            fail_on=[self.cookies])
        self.assertFalse(restore_cookie_store_acls(self.profile, store=store))

    def test_a_failure_on_the_directory_stops_without_touching_files(self):
        store = FakeDaclStore({self.network: [allow(CAPABILITY)], self.cookies: [allow(CAPABILITY)]},
                              fail_on=[self.network])
        self.assertFalse(restore_cookie_store_acls(self.profile, store=store))
        self.assertEqual(store.calls, [self.network])

    def test_restore_is_a_no_op_off_windows_without_an_injected_layer(self):
        with patch.object(acl, "os") as fake_os, \
                patch.object(acl, "_Win32DaclStore", side_effect=AssertionError("touched ACL")):
            fake_os.name = "posix"
            self.assertTrue(restore_cookie_store_acls(self.profile))

    def test_a_missing_store_directory_is_a_successful_no_op(self):
        empty = Path(self.temporary.name) / "empty-profile"
        self.assertTrue(restore_cookie_store_acls(empty, store=FakeDaclStore({})))


class GateIntegrationTests(unittest.TestCase):
    """The reuse gate receives the restore result and fails closed on False."""

    def test_pre_gate_restore_failure_refuses_with_browser_profile_unsafe(self):
        from services.applications import browser_profiles
        from services.applications.browser_profiles import BrowserProfileUnsafe, browser_profile_path

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(browser_profiles, "restore_cookie_store_acls", return_value=False):
            with self.assertRaises(BrowserProfileUnsafe):
                browser_profile_path(Path(directory) / "app", initialize=True)

    def test_pre_gate_restore_runs_only_on_launch_initialisation(self):
        from services.applications import browser_profiles
        from services.applications.browser_profiles import browser_profile_path

        with tempfile.TemporaryDirectory() as directory:
            app = Path(directory) / "app"
            app.mkdir()
            with patch.object(browser_profiles, "restore_cookie_store_acls",
                              return_value=True) as restore:
                browser_profile_path(app, initialize=True)
                browser_profile_path(app)
        self.assertEqual(restore.call_count, 1)


if __name__ == "__main__":
    unittest.main()
