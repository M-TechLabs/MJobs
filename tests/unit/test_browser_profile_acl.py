"""Owned-session capability-ACE attribution for saved browser profiles.

Behaviour under test: a baseline of capability allow ACEs is taken before the
owned browser launches; after it exits, only ACEs absent from that baseline are
removed. Every check here uses a temporary directory and a fake DACL store, so
no real ACL is read or written. Real ACLs and Chromium live in
tests/integration/test_browser_profile_acl_windows.py.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from services.applications import browser_profile_acl as acl
from services.applications.browser_profile_acl import (
    AclEntry, BrowserProfileACLError, begin_session, cookie_store_objects,
    session_blocked, select_removals,
)

CAPABILITY = "S-1-15-3-1024-395641907-2340533657-1796656376-1949871151-3167452726-3934347287-2361051074-3061173417"
OTHER_CAPABILITY = "S-1-15-3-1024-1-2-3-4-5-6-7-8"
OWNER = "S-1-5-21-1-2-3-1001"
SYSTEM = "S-1-5-18"
USERS = "S-1-5-32-545"
APP_PACKAGE = "S-1-15-2-1-2-3-4-5-6-7-8"


class FakeDaclStore:
    """In-memory DACLs. ACE identity is (type, sid, flags), like the raw bytes."""

    def __init__(self, dacls, *, fail_on=(), fail_read=False):
        self.dacls = {Path(path): [self._entry(i, *ace) for i, ace in enumerate(entries)]
                      for path, entries in dacls.items()}
        self.calls = []
        self.fail_on = {Path(item) for item in fail_on}
        self.fail_read = fail_read

    @staticmethod
    def _entry(index, ace_type, sid, flags=0):
        return AclEntry(index=index, ace_type=ace_type, sid=sid, key=(ace_type, sid, flags),
                        identity=(ace_type, sid))

    def read(self, path):
        if self.fail_read:
            raise BrowserProfileACLError()
        return list(self.dacls.get(Path(path), []))

    def rewrite(self, path, select):
        path = Path(path)
        self.calls.append(path)
        if path in self.fail_on:
            raise BrowserProfileACLError()
        entries = self.dacls.get(path, [])
        drop = select(entries)
        kept = [e for e in entries if e.index not in drop]
        self.dacls[path] = [AclEntry(i, e.ace_type, e.sid, e.key, e.identity)
                            for i, e in enumerate(kept)]
        return len(drop)

    def sids(self, path):
        return [(e.ace_type, e.sid, e.key[2]) for e in self.dacls.get(Path(path), [])]


def allow(sid, flags=0):
    return (0, sid, flags)


def deny(sid, flags=0):
    return (1, sid, flags)


class SelectionRuleTests(unittest.TestCase):
    def test_only_allow_aces_for_capability_sids_are_selected_without_baseline(self):
        entries = [
            AclEntry(0, 0, OWNER, "a", None), AclEntry(1, 0, CAPABILITY, "b", None),
            AclEntry(2, 0, SYSTEM, "c", None), AclEntry(3, 1, CAPABILITY, "d", None),
            AclEntry(4, 0, USERS, "e", None), AclEntry(5, 0, APP_PACKAGE, "f", None),
            AclEntry(6, 0, "S-1-15-3", "g", None),
        ]
        self.assertEqual(select_removals(entries, baseline=frozenset()), frozenset({1}))

    def test_baseline_identity_keeps_inherited_copy_of_a_preexisting_grant(self):
        inherited = AclEntry(0, 0, CAPABILITY, "copy", (0, CAPABILITY))
        self.assertEqual(select_removals([inherited], baseline=frozenset(),
                                         baseline_identities=frozenset({(0, CAPABILITY)})),
                         frozenset())

    def test_baseline_keys_are_never_selected(self):
        entries = [AclEntry(0, 0, CAPABILITY, "pre", None), AclEntry(1, 0, CAPABILITY, "new", None)]
        self.assertEqual(select_removals(entries, baseline=frozenset({"pre"})), frozenset({1}))

    def test_empty_dacl_selects_nothing(self):
        self.assertEqual(select_removals([], baseline=frozenset()), frozenset())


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
            "Default/Network/NetworkDataMigrated", "Default/Network/sub/deep.bin",
            "Default/blob_storage/secret.bin", "Default/Preferences",
            directories=("Default/Network/sub",),
        )
        names = sorted(p.relative_to(self.profile).as_posix()
                       for p in cookie_store_objects(self.profile))
        self.assertEqual(names, [
            "Default/Network", "Default/Network/Cookies",
            "Default/Network/Cookies-journal", "Default/Network/NetworkDataMigrated",
        ])

    def test_missing_network_directory_has_no_objects(self):
        self.assertEqual(cookie_store_objects(self.profile), ())

    def test_symlinked_entry_inside_network_refuses(self):
        self.make("Default/Network/Cookies")
        target = Path(self.temporary.name) / "outside.bin"
        target.write_bytes(b"x")
        try:
            os.symlink(target, self.profile / "Default" / "Network" / "link")
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation unavailable")
        with self.assertRaises(BrowserProfileACLError):
            cookie_store_objects(self.profile)


def _make_directory_link(link, target):
    """Create a symlink, or a junction on Windows, without elevated privileges."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        raise unittest.SkipTest("directory link creation unavailable")
    result = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise unittest.SkipTest("junction creation unavailable")


class SessionAttributionTests(unittest.TestCase):
    """Only ACEs that did not exist before launch are removed on close."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "app"
        self.profile_root = self.root / "browser-profile"
        self.profile = self.profile_root
        self.network = self.profile / "Default" / "Network"
        self.network.mkdir(parents=True)
        self.cookies = self.network / "Cookies"
        self.cookies.write_bytes(b"x")

    def test_preexisting_capability_ace_is_preserved_on_close(self):
        store = FakeDaclStore({
            self.network: [allow(CAPABILITY, 0x0b), allow(OWNER)],
            self.cookies: [allow(OWNER)],
        })
        session = begin_session(self.profile_root, self.profile, store=store)
        self.assertTrue(session.end())
        self.assertIn((0, CAPABILITY, 0x0b), store.sids(self.network))

    def test_browser_added_capability_ace_is_removed_and_owner_kept(self):
        store = FakeDaclStore({self.network: [allow(OWNER)], self.cookies: [allow(OWNER)]})
        session = begin_session(self.profile_root, self.profile, store=store)
        # Chromium adds its ACE during the session.
        store.dacls[self.network].append(AclEntry(1, 0, CAPABILITY, (0, CAPABILITY, 0), (0, CAPABILITY)))
        store.dacls[self.cookies].append(AclEntry(1, 0, CAPABILITY, (0, CAPABILITY, 0x10), (0, CAPABILITY)))
        self.assertTrue(session.end())
        self.assertEqual(store.sids(self.network), [(0, OWNER, 0)])
        self.assertEqual(store.sids(self.cookies), [(0, OWNER, 0)])

    def test_mixed_preexisting_and_browser_added_only_removes_the_new_one(self):
        store = FakeDaclStore({self.network: [allow(CAPABILITY, 0x0b), allow(USERS)]})
        session = begin_session(self.profile_root, self.profile, store=store)
        store.dacls[self.network].append(AclEntry(2, 0, OTHER_CAPABILITY,
                                                  (0, OTHER_CAPABILITY, 0), (0, OTHER_CAPABILITY)))
        self.assertTrue(session.end())
        self.assertEqual(store.sids(self.network),
                         [(0, CAPABILITY, 0x0b), (0, USERS, 0)])

    def test_file_created_during_session_is_fully_attributed_to_the_browser(self):
        store = FakeDaclStore({self.network: [allow(OWNER)], self.cookies: [allow(OWNER)]})
        session = begin_session(self.profile_root, self.profile, store=store)
        journal = self.network / "Cookies-journal"
        journal.write_bytes(b"j")
        store.dacls[journal] = [AclEntry(0, 0, CAPABILITY, (0, CAPABILITY, 0x10), (0, CAPABILITY))]
        self.assertTrue(session.end())
        self.assertIn(journal, store.calls)
        self.assertEqual(store.sids(journal), [])

    def test_other_trustees_and_deny_aces_are_never_touched(self):
        store = FakeDaclStore({self.network: [allow(OWNER), deny(CAPABILITY), allow(USERS)]})
        session = begin_session(self.profile_root, self.profile, store=store)
        self.assertTrue(session.end())
        self.assertEqual(store.sids(self.network),
                         [(0, OWNER, 0), (1, CAPABILITY, 0), (0, USERS, 0)])

    def test_named_review_profile_uses_the_same_exact_attribution(self):
        named = self.profile_root / "review"
        network = named / "Default" / "Network"
        network.mkdir(parents=True)
        store = FakeDaclStore({network: [allow(OWNER)]})
        session = begin_session(self.profile_root, named, store=store)
        store.dacls[network].append(AclEntry(1, 0, CAPABILITY, (0, CAPABILITY, 0), (0, CAPABILITY)))
        self.assertTrue(session.end())
        self.assertEqual(store.sids(network), [(0, OWNER, 0)])
        self.assertEqual(store.calls, [network])

    def test_blob_storage_and_other_trees_are_never_visited(self):
        blob = self.profile / "Default" / "blob_storage"
        blob.mkdir(parents=True)
        (blob / "a.bin").write_bytes(b"x")
        store = FakeDaclStore({self.network: [allow(OWNER)]})
        session = begin_session(self.profile_root, self.profile, store=store)
        self.assertTrue(session.end())
        self.assertEqual({p.relative_to(self.profile).as_posix() for p in store.calls},
                         {"Default/Network", "Default/Network/Cookies"})


class SessionLockTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.profile_root = Path(self.temporary.name) / "app" / "browser-profile"
        (self.profile_root / "Default" / "Network").mkdir(parents=True)

    def test_second_session_on_the_same_profile_is_refused_while_the_first_is_live(self):
        first = begin_session(self.profile_root, self.profile_root, store=FakeDaclStore({}))
        self.assertTrue(session_blocked(self.profile_root))
        with self.assertRaises(BrowserProfileACLError):
            begin_session(self.profile_root, self.profile_root, store=FakeDaclStore({}))
        self.assertTrue(first.end())
        self.assertFalse(session_blocked(self.profile_root))
        begin_session(self.profile_root, self.profile_root, store=FakeDaclStore({})).end()

    def test_a_second_session_cannot_remove_the_first_sessions_baseline_entries(self):
        network = self.profile_root / "Default" / "Network"
        store = FakeDaclStore({network: [allow(CAPABILITY, 0x0b)]})
        first = begin_session(self.profile_root, self.profile_root, store=store)
        with self.assertRaises(BrowserProfileACLError):
            begin_session(self.profile_root, self.profile_root, store=store)
        self.assertTrue(first.end())
        self.assertEqual(store.sids(network), [(0, CAPABILITY, 0x0b)])

    def test_failed_snapshot_releases_the_lock(self):
        with self.assertRaises(BrowserProfileACLError):
            begin_session(self.profile_root, self.profile_root,
                          store=FakeDaclStore({}, fail_read=True))
        self.assertFalse(session_blocked(self.profile_root))

    def test_abandon_releases_the_lock_and_keeps_the_gate_closed(self):
        session = begin_session(self.profile_root, self.profile_root, store=FakeDaclStore({}))
        session.abandon()
        self.assertTrue(session_blocked(self.profile_root))
        with self.assertRaises(BrowserProfileACLError):
            begin_session(self.profile_root, self.profile_root, store=FakeDaclStore({}))


class SessionFailureTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.profile_root = Path(self.temporary.name) / "app" / "browser-profile"
        self.network = self.profile_root / "Default" / "Network"
        self.network.mkdir(parents=True)
        (self.network / "Cookies").write_bytes(b"x")

    def test_removal_failure_returns_false_and_marks_the_profile_pending(self):
        store = FakeDaclStore({self.network: [allow(OWNER)]}, fail_on=[self.network])
        session = begin_session(self.profile_root, self.profile_root, store=store)
        self.assertFalse(session.end())
        self.assertTrue(acl.pending_restore(self.profile_root))

    def test_pending_marker_refuses_every_later_session(self):
        store = FakeDaclStore({self.network: [allow(OWNER)]}, fail_on=[self.network])
        begin_session(self.profile_root, self.profile_root, store=store).end()
        with self.assertRaises(BrowserProfileACLError):
            begin_session(self.profile_root, self.profile_root, store=FakeDaclStore({}))

    def test_reparse_ancestor_before_launch_is_refused_and_not_modified(self):
        outside = Path(self.temporary.name) / "outside"
        (outside / "Network").mkdir(parents=True)
        store_target = outside / "Network" / "Cookies"
        store_target.write_bytes(b"x")
        network_default = self.profile_root / "Default"
        network_default.rename(self.profile_root / "Default-real")
        _make_directory_link(network_default, outside)
        store = FakeDaclStore({outside / "Network": [allow(CAPABILITY)]})
        with self.assertRaises(BrowserProfileACLError):
            begin_session(self.profile_root, self.profile_root, store=store)
        self.assertEqual(store.calls, [])

    def test_reparse_profile_directory_is_refused(self):
        outside = Path(self.temporary.name) / "elsewhere"
        outside.mkdir()
        app = Path(self.temporary.name) / "app2"
        (app / "browser-profile").mkdir(parents=True)
        _make_directory_link(app / "browser-profile" / "Default", outside)
        with self.assertRaises(BrowserProfileACLError):
            begin_session(app / "browser-profile", app / "browser-profile",
                          store=FakeDaclStore({}))


class OwnedRootAdmissionTests(unittest.TestCase):
    """The owned-session entry point only attributes the gate-resolved profile."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.app = Path(self.temporary.name) / "app"
        self.app.mkdir()

    def test_profile_outside_the_owned_root_is_refused(self):
        from services.applications.browser_profiles import (
            BrowserProfileUnsafe, begin_owned_browser_session, browser_profile_path,
        )
        owned = browser_profile_path(self.app, initialize=True)
        outside = Path(self.temporary.name) / "elsewhere" / "browser-profile"
        outside.mkdir(parents=True)
        with self.assertRaises(BrowserProfileUnsafe):
            begin_owned_browser_session(outside)
        self.assertFalse(session_blocked(owned))

    def test_named_profile_that_is_not_the_pinned_selection_is_refused(self):
        from services.applications.browser_profiles import (
            BrowserProfileUnsafe, begin_owned_browser_session, browser_profile_path,
        )
        pinned = browser_profile_path(self.app, initialize=True)
        other = pinned / "review"
        other.mkdir(parents=True)
        with self.assertRaises(BrowserProfileUnsafe):
            begin_owned_browser_session(other)

    def test_owned_profile_round_trip_keeps_existing_reuse_path_working(self):
        from services.applications.browser_profiles import (
            begin_owned_browser_session, browser_profile_path,
        )
        profile = browser_profile_path(self.app, initialize=True)
        session = begin_owned_browser_session(profile)
        self.assertTrue(session_blocked(profile))
        self.assertTrue(session.end())
        self.assertFalse(session_blocked(profile))
        self.assertEqual(browser_profile_path(self.app), profile)
        self.assertEqual(browser_profile_path(self.app, initialize=True), profile)


if __name__ == "__main__":
    unittest.main()
