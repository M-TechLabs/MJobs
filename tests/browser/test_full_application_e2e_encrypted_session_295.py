"""The existing full mock confirmation journey accepts one encrypted empty fixture session."""
import json
import os
import subprocess
import sys
import unittest

from sqlalchemy import select
from packages.persistence import models as m
from services.documents.generate import prepare
from tests.browser.test_full_application_e2e_213 import FullApplicationE2EBrowserTests
from tests.browser.encrypted_mock_session_runner import EncryptedMockSessionMixin, _SESSION_WORKER
from tests.browser.test_mock_run_controls import ROOT

@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file()
    and os.environ.get("MJOBS_RUN_ENCRYPTED_MOCK_JOURNEY_295") == "1",
    "Build apps/web and set MJOBS_RUN_ENCRYPTED_MOCK_JOURNEY_295=1 to run this fixture proof",
)
class EncryptedSessionFullApplicationE2ETests(EncryptedMockSessionMixin, FullApplicationE2EBrowserTests):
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

# Keep pytest from collecting the unmodified inherited source class a second time.
globals().pop("FullApplicationE2EBrowserTests", None)
