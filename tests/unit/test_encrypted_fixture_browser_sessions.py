"""Negative and positive controls for the isolated encrypted browser fixture."""
from pathlib import Path
import base64
import json
import secrets
import unittest

from fixtures.encrypted_browser_sessions import (
    EncryptedFixtureSessionError,
    decrypt_cookie_state,
    encrypt_cookie_state,
    revoke_cookie_state,
)
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory


class EncryptedFixtureBrowserSessionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = PrivateTemporaryDirectory(prefix="mjobs-fixture-browser-session-")
        self.root = Path(self.temporary.name)
        self.key = secrets.token_bytes(32)
        self.scope = dict(workspace_id="synthetic-workspace", profile_id="synthetic-profile",
                          session_id="session-a", origin="http://127.0.0.1:49153")

    def tearDown(self):
        self.temporary.cleanup()

    def save(self, value="synthetic-cookie-a", **overrides):
        args = {**self.scope, **overrides}
        now = args.pop("now", 100)
        return encrypt_cookie_state(root=self.root, key=self.key, cookie_value=value, now=now, **args)

    def load(self, **overrides):
        options = {**self.scope, **overrides}
        now = options.pop("now", 101)
        return decrypt_cookie_state(root=self.root, key=self.key, now=now, **options)

    def test_round_trip_is_cookie_only_and_ciphertext_hides_value(self):
        path = self.save()
        raw = path.read_bytes()
        self.assertNotIn(b"synthetic-cookie-a", raw)
        self.assertLessEqual(len(raw), 4096 + 128)
        state = self.load()
        self.assertEqual(state["origins"], [])
        self.assertEqual(len(state["cookies"]), 1)
        cookie = state["cookies"][0]
        self.assertEqual(cookie["value"], "synthetic-cookie-a")
        self.assertEqual(cookie["domain"], "127.0.0.1")
        self.assertEqual(cookie["path"], "/")
        self.assertEqual(cookie["expires"], -1)
        self.assertTrue(cookie["httpOnly"])

    def test_wrong_key_and_each_swapped_scope_fail_closed(self):
        path = self.save()
        changes = ({"key": secrets.token_bytes(32)}, {"workspace_id": "other-workspace"},
                   {"profile_id": "other-profile"}, {"session_id": "session-b"},
                   {"origin": "http://127.0.0.1:49154"})
        for change in changes:
            with self.subTest(change=tuple(change)):
                args = {**self.scope}
                key = self.key
                if "key" in change:
                    key = change["key"]
                else:
                    args.update(change)
                with self.assertRaises(EncryptedFixtureSessionError):
                    decrypt_cookie_state(root=self.root, key=key, now=101, **args)
        with self.assertRaises(EncryptedFixtureSessionError):
            revoke_cookie_state(root=self.root, key=secrets.token_bytes(32), **self.scope)
        self.assertTrue(path.exists())

    def test_expiry_revoke_malformed_and_oversized_ciphertext_fail_closed(self):
        path = self.save()
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load(now=221)
        path.write_text("{", encoding="ascii")
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load()
        path.write_bytes(b"x" * 5000)
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load()
        self.save()
        revoke_cookie_state(root=self.root, key=self.key, **self.scope)
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load()

    def test_scoped_paths_coexist_and_revoke_does_not_delete_other_scope(self):
        path_a = self.save()
        scope_b = {**self.scope, "profile_id": "synthetic-profile-b",
                   "origin": "http://127.0.0.1:49154"}
        path_b = encrypt_cookie_state(root=self.root, key=self.key,
                                      cookie_value="synthetic-cookie-b", now=100, **scope_b)
        self.assertNotEqual(path_a, path_b)
        self.assertEqual(self.load()["cookies"][0]["value"], "synthetic-cookie-a")
        self.assertEqual(decrypt_cookie_state(root=self.root, key=self.key, now=101,
                                              **scope_b)["cookies"][0]["value"],
                         "synthetic-cookie-b")
        revoke_cookie_state(root=self.root, key=self.key, **scope_b)
        self.assertFalse(path_b.exists())
        self.assertTrue(path_a.exists())
        revoke_cookie_state(root=self.root, key=self.key, **self.scope)
        self.assertFalse(path_a.exists())

    def test_invalid_clocks_and_non_integer_version_reject(self):
        for now in (True, -1, float("nan"), float("inf"), 10**1000):
            with self.subTest(now=str(now)[:30]), self.assertRaises(EncryptedFixtureSessionError):
                self.save(now=now)
        path = self.save()
        for now in (True, -1, float("nan"), float("inf"), 10**1000):
            with self.subTest(read_now=str(now)[:30]), self.assertRaises(EncryptedFixtureSessionError):
                self.load(now=now)
        envelope = json.loads(path.read_text(encoding="ascii"))
        envelope["version"] = True
        path.write_text(json.dumps(envelope), encoding="ascii")
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load()

    def test_tampered_and_swapped_ciphertexts_fail_closed(self):
        path_a = self.save()
        envelope_a = json.loads(path_a.read_text(encoding="ascii"))
        encrypted = bytearray(base64.b64decode(envelope_a["ciphertext"]))
        encrypted[-1] ^= 1
        envelope_a["ciphertext"] = base64.b64encode(encrypted).decode("ascii")
        path_a.write_text(json.dumps(envelope_a), encoding="ascii")
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load()

        self.save()
        path_b = self.save(value="synthetic-cookie-b", session_id="session-b")
        bytes_a, bytes_b = path_a.read_bytes(), path_b.read_bytes()
        path_a.write_bytes(bytes_b)
        path_b.write_bytes(bytes_a)
        with self.assertRaises(EncryptedFixtureSessionError):
            self.load()

    def test_invalid_origin_cookie_shape_and_key_are_rejected(self):
        with self.assertRaises(EncryptedFixtureSessionError):
            self.save(workspace_id="personal-workspace")
        for origin in ("https://127.0.0.1:49153", "http://localhost:49153",
                       "http://127.0.0.1:49153/path", "http://127.0.0.1:49153.evil/"):
            with self.subTest(origin=origin), self.assertRaises(EncryptedFixtureSessionError):
                self.save(origin=origin)
        for value in ("", "bad value", "x" * 1025):
            with self.subTest(value_length=len(value)), self.assertRaises(EncryptedFixtureSessionError):
                self.save(value=value)
        with self.assertRaises(EncryptedFixtureSessionError):
            encrypt_cookie_state(root=self.root, key=b"short", cookie_value="synthetic", **self.scope)


if __name__ == "__main__":
    unittest.main()
