"""The existing full mock confirmation journey accepts one encrypted empty fixture session."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from playwright.sync_api import expect
from sqlalchemy import select

from packages.persistence import models as m
from services.credentials.vault import CredentialCipher
from tests.browser.test_full_application_e2e_213 import FullApplicationE2EBrowserTests
from tests.browser.test_mock_run_controls import ROOT


_SESSION_PROVIDER = "mjobs-fixture-browser-session-v1"
_BINDING_DOMAIN = b"mjobs-fixture-mock-browser-session-v1\0"
_SESSION_WORKER = r'''
import base64, hashlib, json, sys, time
from datetime import datetime, timezone
from services.applications.mock_adapter import FixtureMockBrowserSession
from services.credentials.vault import CredentialCipher
from workers.tasks import execute_operation

raw = sys.stdin.read(65537)
if len(raw) > 65536:
    raise ValueError("FIXTURE_MOCK_SESSION_INPUT_TOO_LARGE")
envelope = json.loads(raw)
if type(envelope) is not dict or set(envelope) != {
        "application_id", "profile_id", "origin", "key", "ciphertext"}:
    raise ValueError("FIXTURE_MOCK_SESSION_INPUT_INVALID")
key = base64.b64decode(envelope["key"], validate=True)
ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
if len(key) != 32 or len(ciphertext) > 8192:
    raise ValueError("FIXTURE_MOCK_SESSION_INPUT_INVALID")
key_material = base64.b64encode(key).decode("ascii")
scope = {"application_id": envelope["application_id"],
         "profile_id": envelope["profile_id"], "origin": envelope["origin"]}
plaintext = CredentialCipher.from_key_material(key_material).decrypt(
    scope["profile_id"], "mjobs-fixture-browser-session-v1", ciphertext)
document = json.loads(plaintext)
if type(document) is not dict or set(document) != {"binding", "expires_at", "storage_state"}:
    raise ValueError("FIXTURE_MOCK_SESSION_DOCUMENT_INVALID")
canonical = json.dumps(scope, sort_keys=True, separators=(",", ":")).encode("utf-8")
binding = hashlib.sha256(b"mjobs-fixture-mock-browser-session-v1\0" + canonical).hexdigest()
if document["binding"] != binding:
    raise ValueError("FIXTURE_MOCK_SESSION_BINDING_INVALID")
storage_state = document["storage_state"]
if type(storage_state) is not dict or set(storage_state) != {"cookies"} or storage_state["cookies"] != []:
    raise ValueError("FIXTURE_MOCK_SESSION_COOKIE_SHAPE_INVALID")
expires_at = document["expires_at"]
if type(expires_at) not in (int, float) or not time.time() < expires_at <= time.time() + 60:
    raise ValueError("FIXTURE_MOCK_SESSION_EXPIRED_OR_UNBOUNDED")
capability = FixtureMockBrowserSession(
    application_id=scope["application_id"], profile_id=scope["profile_id"],
    origin=scope["origin"], expires_at=datetime.fromtimestamp(expires_at, timezone.utc))
result = execute_operation(sys.argv[1], fixture_browser_session=capability)
print(json.dumps(result, separators=(",", ":")))
'''


class EncryptedSessionFullApplicationE2ETests(FullApplicationE2EBrowserTests):
    def _encrypted_session_stdin(self, *, expired=False, tampered=False,
                                 scope_tampered=False):
        scope = {
            "application_id": self.app_id or "synthetic-encrypted-session-test",
            "profile_id": "fixture",
            "origin": self.fixture,
        }
        canonical = json.dumps(scope, sort_keys=True, separators=(",", ":")).encode("utf-8")
        document = {
            "binding": hashlib.sha256(_BINDING_DOMAIN + canonical).hexdigest(),
            "expires_at": time.time() - 1 if expired else time.time() + 45,
            "storage_state": {"cookies": []},
        }
        key = os.urandom(32)
        cipher = CredentialCipher(key)
        ciphertext = cipher.encrypt(
            scope["profile_id"], _SESSION_PROVIDER,
            json.dumps(document, sort_keys=True, separators=(",", ":")))
        if tampered:
            ciphertext = ciphertext[:-1] + bytes((ciphertext[-1] ^ 1,))
        ciphertext_path = Path(self.root) / "fixture-mock-session.ciphertext"
        ciphertext_path.write_bytes(ciphertext)
        envelope = {
            **scope,
            "key": base64.b64encode(key).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext_path.read_bytes()).decode("ascii"),
        }
        if scope_tampered:
            envelope["origin"] = "http://127.0.0.1:1"
        return json.dumps(envelope, separators=(",", ":"))

    def test_expired_and_tampered_envelopes_stop_before_worker_execution(self):
        env = {**os.environ, "MJOBS_DATABASE_URL": self.store.url,
               "MJOBS_OUTPUT_DIR": str(self.root), "MJOBS_MOCK_ORIGIN": self.fixture,
               "MJOBS_OPERATION_MODE": "FIXTURE", "PYTHONUTF8": "1"}
        for options, expected in (({"expired": True}, "EXPIRED_OR_UNBOUNDED"),
                                  ({"tampered": True}, "CREDENTIAL_STORE_UNAVAILABLE"),
                                  ({"scope_tampered": True}, "BINDING_INVALID")):
            with self.subTest(options=options):
                child = subprocess.run(
                    [sys.executable, "-c", _SESSION_WORKER, "must-not-be-claimed"],
                    cwd=ROOT, env=env, input=self._encrypted_session_stdin(**options),
                    capture_output=True, text=True, timeout=30)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(expected, child.stderr)
                self.assertNotIn("must-not-be-claimed", child.stdout)

    def run_worker(self, operation_id, expected_status="COMPLETED", refresh_panel=True,
                   expected_receipt_state=None):
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        if operation["kind"] != "APPLY_MOCK":
            return super().run_worker(operation_id, expected_status, refresh_panel,
                                      expected_receipt_state)

        env = {**os.environ, "MJOBS_DATABASE_URL": self.store.url,
               "MJOBS_OUTPUT_DIR": str(self.root), "MJOBS_MOCK_ORIGIN": self.fixture,
               "MJOBS_OPERATION_MODE": "FIXTURE", "PYTHONUTF8": "1"}
        child = subprocess.run(
            [sys.executable, "-c", _SESSION_WORKER, operation_id], cwd=ROOT, env=env,
            input=self._encrypted_session_stdin(), capture_output=True, text=True, timeout=90)
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        result = json.loads(child.stdout.strip().splitlines()[-1])
        self.assertEqual(result["status"], expected_status, result)
        if refresh_panel:
            expect(self.panel.get_by_role("button", name="Refresh run status", exact=True)).to_be_enabled()
            self.panel.get_by_role("button", name="Refresh run status", exact=True).click()
            expect(self.panel).to_contain_text(expected_receipt_state or expected_status)


# Keep pytest from collecting the unmodified inherited source class a second time.
globals().pop("FullApplicationE2EBrowserTests", None)

