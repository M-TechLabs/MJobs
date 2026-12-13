"""The existing full mock confirmation journey accepts one encrypted empty fixture session."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

from playwright.sync_api import expect
from sqlalchemy import select

from packages.persistence import models as m
from services.credentials.vault import CredentialCipher
from services.documents.generate import prepare
from tests.integration.private_storage_fixture import PrivateTemporaryDirectory
from tests.browser.test_full_application_e2e_213 import FullApplicationE2EBrowserTests
from tests.browser.test_mock_run_controls import ROOT


_SESSION_PROVIDER = "mjobs-fixture-browser-session-v1"
_BINDING_DOMAIN = b"mjobs-fixture-mock-browser-session-v1\0"
_SESSION_WORKER = r'''
import base64, hashlib, json, sys, time
from datetime import datetime, timezone
from services.applications.mock_adapter import FixtureMockBrowserSession
from services.applications import mock_adapter
from services.credentials.vault import CredentialCipher
from workers.tasks import execute_operation

operation_id = sys.argv[1]
if len(sys.argv) > 2 and sys.argv[2] == "negative-no-browser":
    def reject_unexpected_browser():
        raise RuntimeError("ENCRYPTED_SESSION_NEGATIVE_REACHED_BROWSER")
    mock_adapter.sync_playwright = reject_unexpected_browser

raw = sys.stdin.read(65537)
if len(raw) > 65536:
    raise ValueError("FIXTURE_MOCK_SESSION_INPUT_TOO_LARGE")
envelope = json.loads(raw)
if type(envelope) is not dict or set(envelope) != {
        "operation_id", "application_id", "profile_id", "origin", "key", "ciphertext"}:
    raise ValueError("FIXTURE_MOCK_SESSION_INPUT_INVALID")
key = base64.b64decode(envelope["key"], validate=True)
ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
if len(key) != 32 or len(ciphertext) > 8192:
    raise ValueError("FIXTURE_MOCK_SESSION_INPUT_INVALID")
key_material = base64.b64encode(key).decode("ascii")
scope = {"operation_id": envelope["operation_id"],
         "application_id": envelope["application_id"],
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
    operation_id=scope["operation_id"], application_id=scope["application_id"], profile_id=scope["profile_id"],
    origin=scope["origin"], expires_at=datetime.fromtimestamp(expires_at, timezone.utc))
result = execute_operation(operation_id, fixture_browser_session=capability)
print(json.dumps(result, separators=(",", ":")))
'''


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file()
    and os.environ.get("MJOBS_RUN_ENCRYPTED_MOCK_JOURNEY_295") == "1",
    "Build apps/web and set MJOBS_RUN_ENCRYPTED_MOCK_JOURNEY_295=1 to run this fixture proof",
)
class EncryptedSessionFullApplicationE2ETests(FullApplicationE2EBrowserTests):
    def setUp(self):
        super().setUp()
        self.private_session_temp = PrivateTemporaryDirectory(
            prefix="mjobs-encrypted-mock-session-295-")
        self.addCleanup(self.private_session_temp.cleanup)

    def _encrypted_session_stdin(self, operation_id, *, expired=False, tampered=False,
                                 scope_tampered=False):
        scope = {
            "operation_id": operation_id,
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
        ciphertext_path = Path(self.private_session_temp.name) / "fixture-mock-session.ciphertext"
        ciphertext_path.write_bytes(ciphertext)
        envelope = {
            **scope,
            "key": base64.b64encode(key).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext_path.read_bytes()).decode("ascii"),
        }
        if scope_tampered:
            envelope["origin"] = "http://127.0.0.1:1"
        return json.dumps(envelope, separators=(",", ":"))

    def _fixture_child_environment(self):
        allowlisted = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATHEXT", "COMSPEC")
        environment = {name: os.environ[name] for name in allowlisted if name in os.environ}
        environment.update({"MJOBS_DATABASE_URL": self.store.url,
                            "MJOBS_OUTPUT_DIR": str(self.root),
                            "MJOBS_MOCK_ORIGIN": self.fixture,
                            "MJOBS_OPERATION_MODE": "FIXTURE",
                            "PYTHONUTF8": "1"})
        return environment

    def test_expired_and_tampered_envelopes_stop_before_worker_execution(self):
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)
        request_id = "encrypted-negative-295"
        queued = self.context.request.post(
            f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-run",
            data=json.dumps({"request_id": request_id, "submit": False}),
            headers={"Content-Type": "application/json"})
        self.assertEqual(queued.status, 202, queued.text())
        operation_id = queued.json()["operation_id"]
        env = self._fixture_child_environment()
        with self.store.engine.connect() as connection:
            operation_before = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        receipt_before = self.client_receipt(request_id)
        self.assertEqual(operation_before["state"], "QUEUED")
        self.assertFalse(operation_before["params"].get("submit", False))
        for options, expected in (({"expired": True}, "EXPIRED_OR_UNBOUNDED"),
                                  ({"tampered": True}, "CREDENTIAL_STORE_UNAVAILABLE"),
                                  ({"scope_tampered": True}, "BINDING_INVALID")):
            with self.subTest(options=options):
                child = subprocess.run(
                    [sys.executable, "-c", _SESSION_WORKER, operation_id,
                     "negative-no-browser"],
                    cwd=ROOT, env=env,
                    input=self._encrypted_session_stdin(operation_id, **options),
                    capture_output=True, text=True, timeout=30)
                self.assertNotEqual(child.returncode, 0)
                self.assertIn(expected, child.stderr)
                self.assertNotIn("ENCRYPTED_SESSION_NEGATIVE_REACHED_BROWSER", child.stderr)
                with self.store.engine.connect() as connection:
                    operation_after = dict(connection.execute(select(m.operations).where(
                        m.operations.c.id == operation_id)).mappings().one())
                    attempts = connection.execute(select(m.attempts).where(
                        m.attempts.c.application_id == self.app_id)).mappings().all()
                self.assertEqual(operation_after["state"], "QUEUED")
                self.assertEqual(operation_after["attempt_count"], 0)
                self.assertIsNone(operation_after["lease_expires_at"])
                self.assertFalse(operation_after["params"].get("submit", False))
                self.assertEqual(self.store.application(self.app_id)["state"], "PREPARED")
                self.assertEqual(attempts, [])
                self.assertEqual(self.client_receipt(request_id), receipt_before)
                self.assertEqual(self.counts(), {"review": 0, "submit": 0})

    def run_worker(self, operation_id, expected_status="COMPLETED", refresh_panel=True,
                   expected_receipt_state=None):
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
        if operation["kind"] != "APPLY_MOCK":
            code = ("import json,sys;from workers.tasks import execute_operation;"
                    "print(json.dumps(execute_operation(sys.argv[1])))")
            child = subprocess.run(
                [sys.executable, "-c", code, operation_id], cwd=ROOT,
                env=self._fixture_child_environment(), capture_output=True,
                text=True, timeout=90)
            self.assertEqual(child.returncode, 0, child.stderr[-2000:])
            result = json.loads(child.stdout.strip().splitlines()[-1])
            self.assertEqual(result["status"], expected_status, result)
            if refresh_panel:
                expect(self.panel.get_by_role(
                    "button", name="Refresh run status", exact=True)).to_be_enabled()
                self.panel.get_by_role("button", name="Refresh run status", exact=True).click()
                expect(self.panel).to_contain_text(expected_receipt_state or expected_status)
            return result

        env = self._fixture_child_environment()
        child = subprocess.run(
            [sys.executable, "-c", _SESSION_WORKER, operation_id], cwd=ROOT, env=env,
            input=self._encrypted_session_stdin(operation_id), capture_output=True,
            text=True, timeout=90)
        self.assertEqual(child.returncode, 0, child.stderr[-2000:])
        result = json.loads(child.stdout.strip().splitlines()[-1])
        self.assertEqual(result["status"], expected_status, result)
        if refresh_panel:
            expect(self.panel.get_by_role("button", name="Refresh run status", exact=True)).to_be_enabled()
            self.panel.get_by_role("button", name="Refresh run status", exact=True).click()
            expect(self.panel).to_contain_text(expected_receipt_state or expected_status)


# Keep pytest from collecting the unmodified inherited source class a second time.
globals().pop("FullApplicationE2EBrowserTests", None)
