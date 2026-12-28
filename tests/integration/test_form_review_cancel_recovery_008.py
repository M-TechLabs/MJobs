"""Offline HTTP cancel and restart-recovery witness for form review (MJ-REQ-008).

Exercises actual product entry points (`POST /operations/{id}/cancel`,
`GET /operations/{id}`, `workers.application_form_review.handle_form_review`,
`workers.operations.recover_expired`, and `workers.operations.claim`) over a
disposable local SQLite store without Redis, host restart, or external network
side effects.

This does NOT establish physical host restart, power loss, write/fsync crash
durability, RQ maintenance redelivery, or Redis interruption acceptance.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.application_form_review import handle_form_review
from workers.operations import claim, recover_expired


SAFE_ANALYSIS = {
    "status": "REVIEW_REQUIRED",
    "reason": "FORM_REQUIRES_HUMAN_REVIEW",
    "fields": [{
        "id": "email",
        "name": "email",
        "type": "email",
        "required": True,
        "review_reason": None,
    }],
}
GREENHOUSE_URL = "https://boards.greenhouse.io/example/jobs/12345"


class FormReviewCancelRecovery008Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-form-cancel-008-")
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'form-cancel-008.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        with fixture_server() as origin:
            self.origin = origin
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs("fixture")
                       if row["requisition"] == "B")
            self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        application = self.store.application(self.application_id)
        self.route_url = GREENHOUSE_URL
        with self.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"],
            ).values(
                provider="greenhouse",
                tenant="example",
                requisition="12345",
                url=self.route_url,
            ))
        self.route_id = application["route_id"]

    def tearDown(self):
        self.store.engine.dispose()
        self.temp.cleanup()

    def _insert_running_operation(self, request_id):
        params = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "route_id": self.route_id,
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": request_id,
            "input_fingerprint": "b" * 64,
        }
        operation_id = identity("APPLICATION_FORM_REVIEW", self.application_id, params)
        with self.store.engine.begin() as connection:
            connection.execute(m.operations.insert().values(
                id=operation_id,
                kind="APPLICATION_FORM_REVIEW",
                entity_id=self.application_id,
                params=params,
                state="RUNNING",
                error=None,
                updated_at=now(),
                attempt_count=1,
                cancel_requested=False,
                lease_expires_at=(
                    datetime.now(timezone.utc) + timedelta(minutes=2)
                ).isoformat(),
                last_attempt_at=now(),
            ))
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())

    def _expire_lease(self, operation_id):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(
                lease_expires_at=(
                    datetime.now(timezone.utc) - timedelta(seconds=1)
                ).isoformat(),
            ))

    def _reopen_store(self):
        self.store.engine.dispose()
        self.store = Store(self.database_url)
        self.store.bind_workspace_mode("FIXTURE")
        return self.store

    def _audit_events(self, store, operation_id):
        with store.engine.connect() as connection:
            rows = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "APPLICATION_FORM_REVIEW",
            )).mappings()
            return [dict(row) for row in rows
                    if row["payload"].get("operation_id") == operation_id]

    def test_http_cancel_after_committed_receipt_reconciles_completed_on_restart(self):
        operation = self._insert_running_operation("cancel-008-committed")
        first_fetch = Mock(return_value="<form><input type='email' name='email'></form>")
        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        with patch("workers.application_form_review.analyze_application_form", parser):
            committed = handle_form_review(
                self.store, operation, fetch_html=first_fetch, check=lambda: None,
            )

        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            cancel_resp = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(cancel_resp.status_code, 202, cancel_resp.text)
            cancel_body = cancel_resp.json()
            self.assertEqual(cancel_body["state"], "RUNNING")
            self.assertTrue(cancel_body["cancel_requested"])

        self._expire_lease(operation["id"])
        reopened = self._reopen_store()
        self.assertEqual(recover_expired(reopened), 1)

        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            readback = client.get(f"/operations/{operation['id']}")
            self.assertEqual(readback.status_code, 200, readback.text)
            saved = readback.json()
            self.assertEqual(saved["state"], "COMPLETED")
            self.assertIsNone(saved["error"])
            self.assertFalse(saved["cancel_requested"])
            self.assertEqual(saved["progress"], 100)
            self.assertEqual(saved["current_step"], "COMPLETED")
            self.assertEqual(saved["recovery_metadata"], {"action": "NONE"})
            self.assertEqual(saved["attempt_count"], 1)
            self.assertIsNone(saved["lease_expires_at"])

            repeat = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(repeat.status_code, 202, repeat.text)
            repeat_body = repeat.json()
            self.assertEqual(repeat_body["reason"], "TERMINAL_OPERATION")
            self.assertEqual(repeat_body["state"], "COMPLETED")
            self.assertFalse(repeat_body["cancel_requested"])

        self.assertIsNone(claim(reopened, operation["id"]))

        replay_fetch = Mock(side_effect=AssertionError("recovery must reuse receipt"))
        replayed = handle_form_review(
            reopened, operation, fetch_html=replay_fetch, check=lambda: None,
        )
        self.assertEqual(replayed, committed)
        replay_fetch.assert_not_called()
        self.assertEqual(parser.call_count, 1)
        self.assertEqual(len(self._audit_events(reopened, operation["id"])), 1)

    def test_http_cancel_without_receipt_terminalizes_cancelled_on_restart(self):
        operation = self._insert_running_operation("cancel-008-no-receipt")

        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            cancel_resp = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(cancel_resp.status_code, 202, cancel_resp.text)
            cancel_body = cancel_resp.json()
            self.assertEqual(cancel_body["state"], "RUNNING")
            self.assertTrue(cancel_body["cancel_requested"])

        self._expire_lease(operation["id"])
        reopened = self._reopen_store()
        self.assertEqual(recover_expired(reopened), 1)

        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            readback = client.get(f"/operations/{operation['id']}")
            self.assertEqual(readback.status_code, 200, readback.text)
            saved = readback.json()
            self.assertEqual(saved["state"], "CANCELLED")
            self.assertEqual(saved["error"], "CANCEL_REQUESTED")
            self.assertTrue(saved["cancel_requested"])
            self.assertEqual(saved["attempt_count"], 1)
            self.assertIsNone(saved["lease_expires_at"])
            self.assertIsNotNone(saved["completed_at"])

            repeat = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(repeat.status_code, 202, repeat.text)
            self.assertEqual(repeat.json()["reason"], "TERMINAL_OPERATION")

        self.assertIsNone(claim(reopened, operation["id"]))
        self.assertEqual(self._audit_events(reopened, operation["id"]), [])

    def test_committed_receipt_survives_cancel_and_fresh_process_recovery(self):
        operation = self._insert_running_operation("cancel-008-fresh-process")
        with patch("workers.application_form_review.analyze_application_form",
                   return_value=deepcopy(SAFE_ANALYSIS)):
            committed = handle_form_review(
                self.store, operation, fetch_html=lambda _: "<form></form>",
                check=lambda: None,
            )
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            self.assertEqual(client.post(
                f"/operations/{operation['id']}/cancel").status_code, 202)
        self._expire_lease(operation["id"])
        self.store.engine.dispose()
        script = """
import json, sys
from sqlalchemy import select
from packages.persistence import models as m
from packages.persistence.store import Store
from workers.operations import recover_expired
store = Store(sys.argv[1])
store.bind_workspace_mode('FIXTURE')
count = recover_expired(store)
with store.engine.connect() as connection:
    operation = dict(connection.execute(select(m.operations).where(
        m.operations.c.id == sys.argv[2])).mappings().one())
print(json.dumps({'count': count, 'operation': operation}, default=str))
store.engine.dispose()
"""
        child = subprocess.run(
            [sys.executable, "-c", script, self.database_url, operation["id"]],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        result = json.loads(child.stdout)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["operation"]["state"], "COMPLETED")
        reopened = self._reopen_store()
        self.assertIsNone(claim(reopened, operation["id"]))
        replay = Mock(side_effect=AssertionError("receipt must prevent another fetch"))
        self.assertEqual(handle_form_review(
            reopened, operation, fetch_html=replay, check=lambda: None), committed)
        replay.assert_not_called()
        self.assertEqual(len(self._audit_events(reopened, operation["id"])), 1)

    def test_cancel_without_receipt_survives_fresh_process_recovery(self):
        operation = self._insert_running_operation("cancel-008-fresh-no-receipt")
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            response = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(response.status_code, 202, response.text)
            self.assertTrue(response.json()["cancel_requested"])
        self._expire_lease(operation["id"])
        self.store.engine.dispose()
        script = """
import json, sys
from packages.persistence.store import Store
from workers.operations import claim, recover_expired
store = Store(sys.argv[1])
store.bind_workspace_mode('FIXTURE')
print(json.dumps({'first': recover_expired(store), 'second': recover_expired(store),
                  'claim': claim(store, sys.argv[2])}, default=str))
store.engine.dispose()
"""
        child = subprocess.run(
            [sys.executable, "-c", script, self.database_url, operation["id"]],
            capture_output=True, text=True, timeout=30, check=False,
        )
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout), {"first": 1, "second": 0, "claim": None})
        reopened = self._reopen_store()
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            response = client.get(f"/operations/{operation['id']}")
            self.assertEqual(response.status_code, 200, response.text)
            saved = response.json()
            self.assertEqual(saved["state"], "CANCELLED")
            self.assertEqual(saved["error"], "CANCEL_REQUESTED")
            self.assertTrue(saved["cancel_requested"])
            self.assertIsNotNone(saved["completed_at"])
            self.assertIsNone(saved["lease_expires_at"])
        self.assertIsNone(claim(reopened, operation["id"]))
        self.assertEqual(self._audit_events(reopened, operation["id"]), [])


if __name__ == "__main__":
    unittest.main()
