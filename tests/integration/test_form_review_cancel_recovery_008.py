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
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, now
from services.applications.form_source_precedence import SOURCE_DATA_AVAILABLE
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from services.operations.progress import record_running_operation_progress
from tests.integration.test_spine import PROFILE
from workers.application_form_review import handle_form_review
from workers.dispatch import enqueue_operation
from workers.operations import (
    OperationCancelled, claim, recover_expired, request_cancel,
)
from workers.tasks import execute_operation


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

    def _wait_for_owned_child_marker(self, process, marker_path, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if marker_path.exists():
                try:
                    return json.loads(marker_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass
            if process.poll() is not None:
                stderr = process.stderr.read() if process.stderr else ""
                self.fail(
                    f"owned child exited before marker: rc={process.returncode} "
                    f"stderr={stderr}",
                )
            time.sleep(0.05)
        self.fail("timed out waiting for owned child marker")

    def _start_owned_child(self, script, *args):
        return subprocess.Popen(
            [sys.executable, "-c", script, *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def _owned_child_ready(self, process, marker, token):
        ready = self._wait_for_owned_child_marker(process, marker)
        self.assertEqual(ready["token"], token)
        self.assertIsNone(process.poll())
        if os.name == "nt":
            # The Windows workspace venv launcher starts the interpreter
            # as its direct child; the marker records that child's parent.
            self.assertEqual(ready["owner_pid"], process.pid)
        else:
            self.assertEqual(ready["pid"], process.pid)
            self.assertEqual(ready["owner_pid"], os.getpid())
        return ready

    def _operation_audit_events(self, store, operation_id):
        with store.engine.connect() as connection:
            rows = connection.execute(select(
                m.audit.c.action, m.audit.c.payload,
            ).where(m.audit.c.entity_id == operation_id)).mappings()
            return [(row["action"], dict(row["payload"])) for row in rows]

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
            self.assertEqual(cancel_body["reason"], "FORM_REVIEW_ALREADY_SAVED")
            self.assertEqual(cancel_body["state"], "RUNNING")
            self.assertFalse(cancel_body["cancel_requested"])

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
            cancel_resp = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(cancel_resp.status_code, 202, cancel_resp.text)
            self.assertEqual(
                cancel_resp.json()["reason"], "FORM_REVIEW_ALREADY_SAVED",
            )
            self.assertFalse(cancel_resp.json()["cancel_requested"])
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

    def test_worker_crash_before_receipt_resumes_attempt_and_fences_stale_worker(self):
        params = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "route_id": self.route_id,
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": "cancel-008-crash-before-receipt",
            "input_fingerprint": "c" * 64,
        }
        operation_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", self.application_id, params,
        )
        marker = self.root / "crash-before-receipt-ready.json"
        token = uuid4().hex
        child_script = """
import json, os, sys, time
from pathlib import Path
from packages.persistence.store import Store
from workers.application_form_review import handle_form_review
from workers.operations import claim
store = Store(sys.argv[1])
store.bind_workspace_mode('FIXTURE')
operation = claim(store, sys.argv[2])
if operation is None:
    raise SystemExit('claim refused')
target = Path(sys.argv[3])
def fetch_html(_url):
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps({
        'pid': os.getpid(),
        'owner_pid': os.getppid(),
        'token': sys.argv[4],
        'operation_id': operation['id'],
        'attempt_count': operation['attempt_count'],
        'state': operation['state'],
    }), encoding='utf-8')
    temporary.replace(target)
    time.sleep(120)
    return '<form></form>'
handle_form_review(store, operation, fetch_html=fetch_html, check=lambda: None)
"""
        process = self._start_owned_child(
            child_script, self.database_url, operation_id, str(marker), token,
        )
        try:
            ready = self._owned_child_ready(process, marker, token)
            self.assertEqual(ready["operation_id"], operation_id)
            self.assertEqual(ready["attempt_count"], 1)
            self.assertEqual(ready["state"], "RUNNING")
            process.kill()
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)

        reopened = self._reopen_store()
        with reopened.engine.connect() as connection:
            stale_operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(stale_operation["state"], "RUNNING")
        self.assertEqual(stale_operation["attempt_count"], 1)
        self.assertFalse(stale_operation["cancel_requested"])
        self.assertEqual(self._audit_events(reopened, operation_id), [])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
        ])

        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            recovered = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["error"], "LEASE_EXPIRED")
        self.assertFalse(recovered["cancel_requested"])
        self.assertEqual(recovered["attempt_count"], 1)
        self.assertEqual(recovered["recovery_metadata"], {"action": "RESUME"})
        self.assertIsNone(recovered["lease_expires_at"])
        self.assertIsNone(recovered["completed_at"])
        self.assertEqual(recovered["retry_count"], 1)
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
        ])

        claimed = claim(reopened, operation_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["state"], "RUNNING")
        self.assertEqual(claimed["attempt_count"], 2)
        self.assertIsNotNone(claimed["lease_expires_at"])

        stale_fetch = Mock(side_effect=AssertionError("stale worker must not fetch"))
        with self.assertRaises(OperationCancelled):
            handle_form_review(
                reopened, stale_operation, fetch_html=stale_fetch, check=lambda: None,
            )
        stale_fetch.assert_not_called()
        self.assertEqual(self._audit_events(reopened, operation_id), [])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
        ])

        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        with patch("workers.application_form_review.analyze_application_form", parser):
            completed = handle_form_review(
                reopened, claimed,
                fetch_html=lambda _: "<form><input type='email' name='email'></form>",
                check=lambda: None,
            )
        self.assertEqual(completed["status"], "REVIEW_REQUIRED")
        self.assertEqual(parser.call_count, 1)
        events = self._audit_events(reopened, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })

        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            saved = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(saved["state"], "COMPLETED")
        self.assertIsNone(saved["error"])
        self.assertFalse(saved["cancel_requested"])
        self.assertEqual(saved["progress"], 100)
        self.assertEqual(saved["current_step"], "COMPLETED")
        self.assertEqual(saved["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(saved["attempt_count"], 2)
        self.assertIsNone(saved["lease_expires_at"])
        self.assertIsNotNone(saved["completed_at"])
        self.assertIsNone(claim(reopened, operation_id))

        replay_fetch = Mock(side_effect=AssertionError("receipt must prevent another fetch"))
        replayed = handle_form_review(
            reopened, claimed, fetch_html=replay_fetch, check=lambda: None,
        )
        self.assertEqual(replayed, completed)
        replay_fetch.assert_not_called()
        self.assertEqual(len(self._audit_events(reopened, operation_id)), 1)
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 2,
            }),
        ])

    def test_worker_killed_after_receipt_commit_recovers_completed(self):
        params = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "route_id": self.route_id,
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": "cancel-008-crash-after-receipt",
            "input_fingerprint": "d" * 64,
        }
        operation_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", self.application_id, params,
        )
        marker = self.root / "crash-after-receipt-ready.json"
        token = uuid4().hex
        child_script = """
import json, os, sys, time
from pathlib import Path
from packages.persistence.store import Store
from workers import application_form_review as form_review
from workers.operations import claim
store = Store(sys.argv[1])
store.bind_workspace_mode('FIXTURE')
operation = claim(store, sys.argv[2])
if operation is None:
    raise SystemExit('claim refused')
form_review.analyze_application_form = lambda *_args, **_kwargs: {
    'status': 'REVIEW_REQUIRED',
    'reason': 'FORM_REQUIRES_HUMAN_REVIEW',
    'fields': [{
        'id': 'email', 'name': 'email', 'type': 'email',
        'required': True, 'review_reason': None,
    }],
}
result = form_review.handle_form_review(
    store, operation,
    fetch_html=lambda _url: "<form><input type='email' name='email'></form>",
    check=lambda: None,
)
target = Path(sys.argv[3])
temporary = target.with_suffix('.tmp')
temporary.write_text(json.dumps({
    'pid': os.getpid(),
    'owner_pid': os.getppid(),
    'token': sys.argv[4],
    'operation_id': operation['id'],
    'attempt_count': operation['attempt_count'],
    'result': result,
}), encoding='utf-8')
temporary.replace(target)
time.sleep(120)
"""
        process = self._start_owned_child(
            child_script, self.database_url, operation_id, str(marker), token,
        )
        try:
            ready = self._owned_child_ready(process, marker, token)
            self.assertEqual(ready["operation_id"], operation_id)
            self.assertEqual(ready["attempt_count"], 1)
            process.kill()
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)

        reopened = self._reopen_store()
        with reopened.engine.connect() as connection:
            crashed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(crashed["state"], "RUNNING")
        self.assertEqual(crashed["attempt_count"], 1)
        self.assertFalse(crashed["cancel_requested"])
        self.assertIsNone(crashed["error"])
        self.assertIsNone(crashed["completed_at"])
        self.assertIsNotNone(crashed["lease_expires_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
        ])
        events = self._audit_events(reopened, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })

        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            saved = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(saved["state"], "COMPLETED")
        self.assertIsNone(saved["error"])
        self.assertFalse(saved["cancel_requested"])
        self.assertEqual(saved["progress"], 100)
        self.assertEqual(saved["current_step"], "COMPLETED")
        self.assertEqual(saved["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(saved["attempt_count"], 1)
        self.assertIsNone(saved["lease_expires_at"])
        self.assertIsNotNone(saved["completed_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])
        self.assertIsNone(claim(reopened, operation_id))

        replay_fetch = Mock(side_effect=AssertionError("receipt must prevent another fetch"))
        replayed = handle_form_review(
            reopened, {
                "id": operation_id,
                "kind": "APPLICATION_FORM_REVIEW",
                "entity_id": self.application_id,
                "params": params,
                "attempt_count": 1,
            },
            fetch_html=replay_fetch, check=lambda: None,
        )
        self.assertEqual(replayed, ready["result"])
        replay_fetch.assert_not_called()
        events_after_replay = self._audit_events(reopened, operation_id)
        self.assertEqual(events_after_replay, events)
        self.assertEqual(len(self._audit_events(reopened, operation_id)), 1)

    def test_worker_paused_before_commit_is_fenced_after_reclaim(self):
        params = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "route_id": self.route_id,
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": "cancel-008-stale-commit",
            "input_fingerprint": "f" * 64,
        }
        operation_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", self.application_id, params,
        )
        marker = self.root / "stale-commit-ready.json"
        release = self.root / "stale-commit-release"
        outcome_path = self.root / "stale-commit-outcome.json"
        token = uuid4().hex
        child_script = """
import json, os, sys, time
from pathlib import Path
from packages.persistence.store import Store
from workers import application_form_review as form_review
from workers.operations import OperationCancelled, claim
store = Store(sys.argv[1])
store.bind_workspace_mode('FIXTURE')
operation = claim(store, sys.argv[2])
if operation is None:
    raise SystemExit('claim refused')
form_review.analyze_application_form = lambda *_args, **_kwargs: {
    'status': 'REVIEW_REQUIRED',
    'reason': 'FORM_REQUIRES_HUMAN_REVIEW',
    'fields': [{
        'id': 'email', 'name': 'email', 'type': 'email',
        'required': True, 'review_reason': None,
    }],
}
target = Path(sys.argv[3])
release = Path(sys.argv[4])
result_path = Path(sys.argv[5])
def fetch_html(_url):
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps({
        'pid': os.getpid(),
        'owner_pid': os.getppid(),
        'token': sys.argv[6],
        'operation_id': operation['id'],
        'attempt_count': operation['attempt_count'],
        'state': operation['state'],
    }), encoding='utf-8')
    temporary.replace(target)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not release.exists():
        time.sleep(0.02)
    if not release.exists():
        raise SystemExit('release timeout')
    return "<form><input type='email' name='email'></form>"
try:
    form_review.handle_form_review(
        store, operation, fetch_html=fetch_html, check=lambda: None,
    )
except BaseException as error:
    outcome = {
        'error': type(error).__name__,
        'cancelled': isinstance(error, OperationCancelled),
        'code': str(error),
    }
else:
    outcome = {'error': None, 'cancelled': False}
temporary = result_path.with_suffix('.tmp')
temporary.write_text(json.dumps(outcome), encoding='utf-8')
temporary.replace(result_path)
store.engine.dispose()
"""
        process = self._start_owned_child(
            child_script, self.database_url, operation_id, str(marker),
            str(release), str(outcome_path), token,
        )
        try:
            ready = self._owned_child_ready(process, marker, token)
            self.assertEqual(ready["operation_id"], operation_id)
            self.assertEqual(ready["attempt_count"], 1)
            self.assertEqual(ready["state"], "RUNNING")

            self._expire_lease(operation_id)
            self.assertEqual(recover_expired(self.store), 1)
            claimed = claim(self.store, operation_id)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["attempt_count"], 2)
            self.assertEqual(claimed["state"], "RUNNING")

            release.write_text("release", encoding="utf-8")
            process.wait(timeout=15)
            self.assertEqual(process.returncode, 0, process.stderr.read())
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)

        child_outcome = json.loads(outcome_path.read_text(encoding="utf-8"))
        self.assertTrue(child_outcome["cancelled"])
        self.assertEqual(child_outcome["error"], "OperationCancelled")
        self.assertEqual(
            child_outcome["code"], "Form review operation ownership changed",
        )
        self.assertEqual(self._audit_events(self.store, operation_id), [])
        self.assertEqual(self._operation_audit_events(self.store, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
        ])

        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        with patch("workers.application_form_review.analyze_application_form",
                   parser):
            completed = handle_form_review(
                self.store, claimed,
                fetch_html=lambda _: (
                    "<form><input type='email' name='email'></form>"
                ),
                check=lambda: None,
            )
        self.assertEqual(completed["status"], "REVIEW_REQUIRED")
        self.assertEqual(parser.call_count, 1)
        events = self._audit_events(self.store, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })

        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(self.store), 1)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(saved["state"], "COMPLETED")
        self.assertIsNone(saved["error"])
        self.assertFalse(saved["cancel_requested"])
        self.assertEqual(saved["progress"], 100)
        self.assertEqual(saved["current_step"], "COMPLETED")
        self.assertEqual(saved["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(saved["attempt_count"], 2)
        self.assertIsNone(saved["lease_expires_at"])
        self.assertIsNotNone(saved["completed_at"])
        self.assertIsNone(claim(self.store, operation_id))
        replay_fetch = Mock(side_effect=AssertionError("receipt must prevent another fetch"))
        self.assertEqual(handle_form_review(
            self.store, claimed, fetch_html=replay_fetch, check=lambda: None,
        ), completed)
        replay_fetch.assert_not_called()
        self.assertEqual(self._operation_audit_events(self.store, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 2,
            }),
        ])

    def test_worker_finalization_completes_committed_receipt_after_late_cancel(self):
        params = {
            "profile_id": "fixture",
            "application_id": self.application_id,
            "route_id": self.route_id,
            "route_url": self.route_url,
            "provider": "greenhouse",
            "request_id": "cancel-008-late-cancel",
            "input_fingerprint": "e" * 64,
        }
        operation_id = enqueue_operation(
            self.store, "APPLICATION_FORM_REVIEW", self.application_id, params,
        )
        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        real_handle = handle_form_review
        cancel_result = {}

        def handle_then_request_cancel(store, operation, **_kwargs):
            result = real_handle(
                store, operation,
                fetch_html=lambda _url: (
                    "<form><input type='email' name='email'></form>"
                ),
                check=lambda: None,
            )
            cancel_result.update(request_cancel(store, operation["id"]))
            return result

        environment = {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }
        with patch.dict("os.environ", environment), \
                patch("workers.tasks.handle_form_review",
                      side_effect=handle_then_request_cancel), \
                patch("workers.application_form_review.analyze_application_form",
                      parser):
            outcome = execute_operation(operation_id)

        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertIsNone(outcome["error_category"])
        self.assertEqual(
            cancel_result["reason"], "FORM_REVIEW_ALREADY_SAVED",
        )
        self.assertFalse(cancel_result["cancel_requested"])
        self.assertEqual(parser.call_count, 1)
        with self.store.engine.connect() as connection:
            saved = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())
        self.assertEqual(saved["state"], "COMPLETED")
        self.assertIsNone(saved["error"])
        self.assertFalse(saved["cancel_requested"])
        self.assertEqual(saved["progress"], 100)
        self.assertEqual(saved["current_step"], "COMPLETED")
        self.assertEqual(saved["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(saved["attempt_count"], 1)
        self.assertIsNone(saved["lease_expires_at"])
        self.assertIsNotNone(saved["completed_at"])
        self.assertIsNone(claim(self.store, operation_id))
        events = self._audit_events(self.store, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })
        self.assertEqual(self._operation_audit_events(self.store, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_ATTEMPT_FINISHED", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
                "error_category": None,
            }),
        ])

    def test_late_cancel_after_committed_receipt_is_not_acknowledged_or_audited(self):
        operation = self._insert_running_operation("cancel-008-late-cancel-guard")
        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        with patch("workers.application_form_review.analyze_application_form",
                   parser):
            committed = handle_form_review(
                self.store, operation,
                fetch_html=lambda _url: (
                    "<form><input type='email' name='email'></form>"
                ),
                check=lambda: None,
            )

        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            cancel_resp = client.post(f"/operations/{operation['id']}/cancel")
            self.assertEqual(cancel_resp.status_code, 202, cancel_resp.text)
            cancel_body = cancel_resp.json()
            self.assertEqual(
                cancel_body["reason"], "FORM_REVIEW_ALREADY_SAVED",
            )
            self.assertEqual(cancel_body["state"], "RUNNING")
            self.assertFalse(cancel_body["cancel_requested"])

        with self.store.engine.connect() as connection:
            row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation["id"],
            )).mappings().one())
        self.assertEqual(row["state"], "RUNNING")
        self.assertFalse(row["cancel_requested"])
        self.assertIsNone(row["error"])
        self.assertEqual(
            self._operation_audit_events(self.store, operation["id"]), [],
        )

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
        self.assertIsNone(result["operation"]["error"])
        self.assertFalse(result["operation"]["cancel_requested"])
        reopened = self._reopen_store()
        self.assertEqual(self._operation_audit_events(reopened, operation["id"]), [
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])
        self.assertEqual(len(self._audit_events(reopened, operation["id"])), 1)
        replay_fetch = Mock(
            side_effect=AssertionError("receipt must prevent another fetch"),
        )
        self.assertEqual(handle_form_review(
            reopened, operation, fetch_html=replay_fetch, check=lambda: None,
        ), committed)
        replay_fetch.assert_not_called()
        self.assertEqual(parser.call_count, 1)

    def test_retained_receipt_readback_and_duplicate_delivery_after_interruption(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "cancel-008-readback-duplicate"
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            queued = client.post(path, json={"request_id": request_id})
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]
            initial = client.get(f"{path}/{request_id}")
            self.assertEqual(initial.status_code, 200, initial.text)
            self.assertEqual(initial.json()["state"], "QUEUED")
            self.assertIsNone(initial.json()["analysis"])

        claimed = claim(self.store, operation_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["attempt_count"], 1)
        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        with patch("workers.application_form_review.analyze_application_form",
                   parser):
            committed = handle_form_review(
                self.store, claimed,
                fetch_html=lambda _url: (
                    "<form><input type='email' name='email'></form>"
                ),
                check=lambda: None,
            )
        self.assertEqual(committed["status"], "REVIEW_REQUIRED")
        self.assertEqual(parser.call_count, 1)

        self._expire_lease(operation_id)
        reopened = self._reopen_store()
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            saved = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(saved["state"], "COMPLETED")
        self.assertIsNone(saved["error"])
        self.assertFalse(saved["cancel_requested"])
        self.assertEqual(saved["progress"], 100)
        self.assertEqual(saved["current_step"], "COMPLETED")
        self.assertEqual(saved["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(saved["attempt_count"], 1)
        self.assertIsNone(saved["lease_expires_at"])
        self.assertIsNotNone(saved["completed_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])
        params = saved["params"]
        events = self._audit_events(reopened, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })

        environment = {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }
        replay_parser = Mock(
            side_effect=AssertionError("duplicate delivery must not analyze"),
        )
        replay_client = Mock(
            side_effect=AssertionError("duplicate delivery must not fetch"),
        )
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            readback = client.get(f"{path}/{request_id}")
            self.assertEqual(readback.status_code, 200, readback.text)
            body = readback.json()
            self.assertEqual(body["request_id"], request_id)
            self.assertEqual(body["state"], "COMPLETED")
            self.assertIsNone(body["error_code"])
            self.assertEqual(body["analysis"], deepcopy(SAFE_ANALYSIS))
            self.assertEqual(body["source_precedence"], SOURCE_DATA_AVAILABLE)
            self.assertIsNone(body["ocr"])
            latest = client.get(f"{path}/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json(), body)

            duplicate = client.post(path, json={"request_id": request_id})
            self.assertEqual(duplicate.status_code, 202, duplicate.text)
            self.assertEqual(duplicate.json(), {
                "request_id": request_id,
                "operation_id": operation_id,
                "state": "COMPLETED",
            })
            with patch.dict("os.environ", environment), \
                    patch("workers.application_form_review.analyze_application_form",
                          replay_parser), \
                    patch("workers.tasks.PublicCompanyClient", replay_client):
                duplicated = execute_operation(operation_id)
            self.assertEqual(
                duplicated, {"status": "ALREADY_CLAIMED_OR_CAPACITY"},
            )
            replay_parser.assert_not_called()
            replay_client.assert_not_called()
            after = client.get(f"{path}/{request_id}")
            self.assertEqual(after.status_code, 200, after.text)
            self.assertEqual(after.json(), body)

        self.assertEqual(
            self._audit_events(reopened, operation_id), events,
        )
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])

    def test_ordinary_worker_interruption_after_receipt_checkpoint_preserves_progress(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "cancel-008-progress-checkpoint"
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            queued = client.post(path, json={"request_id": request_id})
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]

        marker = self.root / "checkpoint-ready.json"
        token = uuid4().hex
        child_script = """
import json, os, sys, time
from pathlib import Path
from sqlalchemy import select
from packages.persistence import models as m
from workers import tasks
from workers import application_form_review as form_review
os.environ.update({
    'MJOBS_OPERATION_MODE': 'FIXTURE',
    'MJOBS_DATABASE_URL': sys.argv[1],
    'MJOBS_REDIS_URL': 'redis://127.0.0.1:1/0',
    'MJOBS_MOCK_ORIGIN': 'http://127.0.0.1:1',
    'MJOBS_OUTPUT_DIR': sys.argv[5],
})
class FakeResponse:
    headers = {'content-type': 'text/html; charset=utf-8'}
    content = b"<form><input id='email' name='email' type='email'></form>"
class FakePublicClient:
    def __init__(self, url, check=None, total_timeout=None):
        self.website = url
        self.check = check
    def get(self, url):
        self.check()
        if url != self.website:
            raise AssertionError('Worker requested a different URL')
        response = FakeResponse()
        response.url = url
        return response
    def allowed(self, url):
        return url == self.website
    def close(self):
        pass
tasks.PublicCompanyClient = FakePublicClient
form_review.analyze_application_form = lambda *_args, **_kwargs: {
    'status': 'REVIEW_REQUIRED',
    'reason': 'FORM_REQUIRES_HUMAN_REVIEW',
    'fields': [{
        'id': 'email', 'name': 'email', 'type': 'email',
        'required': True, 'review_reason': None,
    }],
}
real_handle = tasks.handle_form_review
target = Path(sys.argv[3])
def handle_then_checkpoint(store, operation, **kwargs):
    result = real_handle(store, operation, **kwargs)
    with store.engine.connect() as connection:
        row = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation['id'],
        )).mappings().one())
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps({
        'pid': os.getpid(),
        'owner_pid': os.getppid(),
        'token': sys.argv[4],
        'operation_id': operation['id'],
        'attempt_count': row['attempt_count'],
        'state': row['state'],
        'current_step': row['current_step'],
        'progress': row['progress'],
    }), encoding='utf-8')
    temporary.replace(target)
    time.sleep(120)
    return result
tasks.handle_form_review = handle_then_checkpoint
tasks.execute_operation(sys.argv[2])
"""
        process = self._start_owned_child(
            child_script, self.database_url, operation_id, str(marker), token,
            str(self.root / "documents"),
        )
        try:
            ready = self._owned_child_ready(process, marker, token)
            self.assertEqual(ready["operation_id"], operation_id)
            self.assertEqual(ready["attempt_count"], 1)
            self.assertEqual(ready["state"], "RUNNING")
            self.assertEqual(ready["current_step"], "FINALIZING")
            self.assertEqual(ready["progress"], 95)
            process.kill()
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)

        reopened = self._reopen_store()
        with reopened.engine.connect() as connection:
            checkpointed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(checkpointed["state"], "RUNNING")
        self.assertEqual(checkpointed["attempt_count"], 1)
        self.assertEqual(checkpointed["current_step"], "FINALIZING")
        self.assertEqual(checkpointed["progress"], 95)
        self.assertFalse(checkpointed["cancel_requested"])
        self.assertIsNone(checkpointed["error"])
        self.assertIsNone(checkpointed["completed_at"])
        self.assertIsNotNone(checkpointed["lease_expires_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
        ])
        params = checkpointed["params"]
        events = self._audit_events(reopened, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })

        environment = {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }
        replay_parser = Mock(
            side_effect=AssertionError("interrupted resume must not analyze"),
        )
        replay_client = Mock(
            side_effect=AssertionError("interrupted resume must not fetch"),
        )
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            readback = client.get(f"{path}/{request_id}")
            self.assertEqual(readback.status_code, 200, readback.text)
            checkpoint_body = readback.json()
            self.assertEqual(checkpoint_body["request_id"], request_id)
            self.assertEqual(checkpoint_body["state"], "RUNNING")
            self.assertEqual(
                checkpoint_body["analysis"], deepcopy(SAFE_ANALYSIS),
            )
            self.assertEqual(
                checkpoint_body["source_precedence"], SOURCE_DATA_AVAILABLE,
            )
            self.assertIsNone(checkpoint_body["ocr"])
            repeated = client.post(path, json={"request_id": request_id})
            self.assertEqual(repeated.status_code, 202, repeated.text)
            self.assertEqual(repeated.json(), {
                "request_id": request_id,
                "operation_id": operation_id,
                "state": "RUNNING",
            })
            with patch.dict("os.environ", environment), \
                    patch("workers.application_form_review.analyze_application_form",
                          replay_parser), \
                    patch("workers.tasks.PublicCompanyClient", replay_client):
                duplicate = execute_operation(operation_id)
            self.assertEqual(
                duplicate, {"status": "ALREADY_CLAIMED_OR_CAPACITY"},
            )
            replay_parser.assert_not_called()
            replay_client.assert_not_called()
            unchanged = client.get(f"{path}/{request_id}")
            self.assertEqual(unchanged.status_code, 200, unchanged.text)
            self.assertEqual(unchanged.json(), checkpoint_body)

        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            completed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertIsNone(completed["error"])
        self.assertFalse(completed["cancel_requested"])
        self.assertEqual(completed["progress"], 100)
        self.assertEqual(completed["current_step"], "COMPLETED")
        self.assertEqual(completed["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(completed["attempt_count"], 1)
        self.assertIsNone(completed["lease_expires_at"])
        self.assertIsNotNone(completed["completed_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])
        self.assertEqual(self._audit_events(reopened, operation_id), events)
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            final_readback = client.get(f"{path}/{request_id}")
            self.assertEqual(final_readback.status_code, 200, final_readback.text)
            final_body = final_readback.json()
            self.assertEqual(final_body["state"], "COMPLETED")
            self.assertEqual(final_body["analysis"], deepcopy(SAFE_ANALYSIS))
            self.assertEqual(
                final_body["source_precedence"], SOURCE_DATA_AVAILABLE,
            )
            self.assertIsNone(final_body["ocr"])
            latest = client.get(f"{path}/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json(), final_body)
            repeated = client.post(path, json={"request_id": request_id})
            self.assertEqual(repeated.status_code, 202, repeated.text)
            self.assertEqual(repeated.json(), {
                "request_id": request_id,
                "operation_id": operation_id,
                "state": "COMPLETED",
            })
            with patch.dict("os.environ", environment), \
                    patch("workers.application_form_review.analyze_application_form",
                          replay_parser), \
                    patch("workers.tasks.PublicCompanyClient", replay_client):
                duplicate = execute_operation(operation_id)
            self.assertEqual(
                duplicate, {"status": "ALREADY_CLAIMED_OR_CAPACITY"},
            )
            replay_parser.assert_not_called()
            replay_client.assert_not_called()
        self.assertEqual(self._audit_events(reopened, operation_id), events)
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])

    def test_stale_progress_replay_preserves_monotonic_receipt_checkpoint(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "cancel-008-stale-progress-replay"
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            queued = client.post(path, json={"request_id": request_id})
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]

        claimed = claim(self.store, operation_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["attempt_count"], 1)
        self.assertTrue(record_running_operation_progress(
            self.store, operation_id, attempt_count=1,
            current_step="PERSISTING", progress=99,
        ))
        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(self.store), 1)
        with self.store.engine.connect() as connection:
            recovered = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(recovered["state"], "QUEUED")
        self.assertEqual(recovered["attempt_count"], 1)
        self.assertEqual(recovered["progress"], 99)
        self.assertEqual(recovered["current_step"], "RECOVERING")
        self.assertEqual(recovered["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(recovered["retry_count"], 1)
        # A stale progress delivery from the previous attempt cannot write
        # while the recovered operation is queued or after attempt 2 claims.
        self.assertFalse(record_running_operation_progress(
            self.store, operation_id, attempt_count=1,
            current_step="PERSISTING", progress=50,
        ))

        marker = self.root / "stale-progress-checkpoint-ready.json"
        token = uuid4().hex
        child_script = """
import json, os, sys, time
from pathlib import Path
from sqlalchemy import select
from packages.persistence import models as m
from workers import tasks
from workers import application_form_review as form_review
os.environ.update({
    'MJOBS_OPERATION_MODE': 'FIXTURE',
    'MJOBS_DATABASE_URL': sys.argv[1],
    'MJOBS_REDIS_URL': 'redis://127.0.0.1:1/0',
    'MJOBS_MOCK_ORIGIN': 'http://127.0.0.1:1',
    'MJOBS_OUTPUT_DIR': sys.argv[5],
})
class FakeResponse:
    headers = {'content-type': 'text/html; charset=utf-8'}
    content = b"<form><input id='email' name='email' type='email'></form>"
class FakePublicClient:
    def __init__(self, url, check=None, total_timeout=None):
        self.website = url
        self.check = check
    def get(self, url):
        self.check()
        if url != self.website:
            raise AssertionError('Worker requested a different URL')
        response = FakeResponse()
        response.url = url
        return response
    def allowed(self, url):
        return url == self.website
    def close(self):
        pass
tasks.PublicCompanyClient = FakePublicClient
form_review.analyze_application_form = lambda *_args, **_kwargs: {
    'status': 'REVIEW_REQUIRED',
    'reason': 'FORM_REQUIRES_HUMAN_REVIEW',
    'fields': [{
        'id': 'email', 'name': 'email', 'type': 'email',
        'required': True, 'review_reason': None,
    }],
}
real_handle = tasks.handle_form_review
target = Path(sys.argv[3])
def handle_then_checkpoint(store, operation, **kwargs):
    result = real_handle(store, operation, **kwargs)
    with store.engine.connect() as connection:
        row = dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation['id'],
        )).mappings().one())
    temporary = target.with_suffix('.tmp')
    temporary.write_text(json.dumps({
        'pid': os.getpid(),
        'owner_pid': os.getppid(),
        'token': sys.argv[4],
        'operation_id': operation['id'],
        'attempt_count': row['attempt_count'],
        'state': row['state'],
        'current_step': row['current_step'],
        'progress': row['progress'],
    }), encoding='utf-8')
    temporary.replace(target)
    time.sleep(120)
    return result
tasks.handle_form_review = handle_then_checkpoint
tasks.execute_operation(sys.argv[2])
"""
        process = self._start_owned_child(
            child_script, self.database_url, operation_id, str(marker), token,
            str(self.root / "documents"),
        )
        try:
            ready = self._owned_child_ready(process, marker, token)
            self.assertEqual(ready["operation_id"], operation_id)
            self.assertEqual(ready["attempt_count"], 2)
            self.assertEqual(ready["state"], "RUNNING")
            self.assertEqual(ready["current_step"], "FINALIZING")
            self.assertEqual(ready["progress"], 99)
            process.kill()
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)

        reopened = self._reopen_store()
        with reopened.engine.connect() as connection:
            checkpointed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(checkpointed["state"], "RUNNING")
        self.assertEqual(checkpointed["attempt_count"], 2)
        self.assertEqual(checkpointed["current_step"], "FINALIZING")
        self.assertEqual(checkpointed["progress"], 99)
        self.assertFalse(checkpointed["cancel_requested"])
        self.assertIsNone(checkpointed["completed_at"])
        self.assertIsNotNone(checkpointed["lease_expires_at"])

        audit_before_replay = self._operation_audit_events(
            reopened, operation_id,
        )
        self.assertEqual(audit_before_replay, [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING", "current_step": "PERSISTING",
                "progress": 99, "retry_count": 0,
            }),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
        ])
        # Stale progress from attempt 1 delivered after lease recovery and
        # attempt 2's checkpoint must be refused without regressing progress.
        self.assertFalse(record_running_operation_progress(
            reopened, operation_id, attempt_count=1,
            current_step="PERSISTING", progress=100,
        ))
        with reopened.engine.connect() as connection:
            still_checkpointed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(still_checkpointed["state"], "RUNNING")
        self.assertEqual(still_checkpointed["attempt_count"], 2)
        self.assertEqual(still_checkpointed["current_step"], "FINALIZING")
        self.assertEqual(still_checkpointed["progress"], 99)
        self.assertEqual(
            self._operation_audit_events(reopened, operation_id),
            audit_before_replay,
        )
        params = checkpointed["params"]
        events = self._audit_events(reopened, operation_id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })

        environment = {
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_DATABASE_URL": self.database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "documents"),
        }
        replay_parser = Mock(
            side_effect=AssertionError("duplicate resume must not analyze"),
        )
        replay_client = Mock(
            side_effect=AssertionError("duplicate resume must not fetch"),
        )
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            operation_readback = client.get(f"/operations/{operation_id}")
            self.assertEqual(
                operation_readback.status_code, 200, operation_readback.text,
            )
            self.assertEqual(operation_readback.json()["state"], "RUNNING")
            self.assertEqual(
                operation_readback.json()["current_step"], "FINALIZING",
            )
            self.assertEqual(operation_readback.json()["progress"], 99)
            receipt_readback = client.get(f"{path}/{request_id}")
            self.assertEqual(receipt_readback.status_code, 200, receipt_readback.text)
            self.assertEqual(receipt_readback.json()["state"], "RUNNING")
            self.assertEqual(
                receipt_readback.json()["analysis"], deepcopy(SAFE_ANALYSIS),
            )
            with patch.dict("os.environ", environment), \
                    patch("workers.application_form_review.analyze_application_form",
                          replay_parser), \
                    patch("workers.tasks.PublicCompanyClient", replay_client):
                duplicate = execute_operation(operation_id)
            self.assertEqual(
                duplicate, {"status": "ALREADY_CLAIMED_OR_CAPACITY"},
            )
            replay_parser.assert_not_called()
            replay_client.assert_not_called()

        self._expire_lease(operation_id)
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            completed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertIsNone(completed["error"])
        self.assertFalse(completed["cancel_requested"])
        self.assertEqual(completed["progress"], 100)
        self.assertEqual(completed["current_step"], "COMPLETED")
        self.assertEqual(completed["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(completed["attempt_count"], 2)
        self.assertIsNone(completed["lease_expires_at"])
        self.assertIsNotNone(completed["completed_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING", "current_step": "PERSISTING",
                "progress": 99, "retry_count": 0,
            }),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 2,
            }),
        ])
        self.assertEqual(self._audit_events(reopened, operation_id), events)

        # Late progress from either the stale attempt or the completed
        # attempt cannot change terminal state or duplicate the receipt.
        for attempt_count in (1, 2):
            self.assertFalse(record_running_operation_progress(
                reopened, operation_id, attempt_count=attempt_count,
                current_step="PERSISTING", progress=100,
            ))
        with reopened.engine.connect() as connection:
            terminal = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(terminal["state"], "COMPLETED")
        self.assertEqual(terminal["progress"], 100)
        self.assertEqual(terminal["current_step"], "COMPLETED")
        self.assertEqual(self._audit_events(reopened, operation_id), events)
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING", "current_step": "PERSISTING",
                "progress": 99, "retry_count": 0,
            }),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 2,
            }),
        ])
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            final_readback = client.get(f"{path}/{request_id}")
            self.assertEqual(final_readback.status_code, 200, final_readback.text)
            final_body = final_readback.json()
            self.assertEqual(final_body["state"], "COMPLETED")
            self.assertEqual(final_body["analysis"], deepcopy(SAFE_ANALYSIS))
            repeated = client.post(path, json={"request_id": request_id})
            self.assertEqual(repeated.status_code, 202, repeated.text)
            self.assertEqual(repeated.json(), {
                "request_id": request_id,
                "operation_id": operation_id,
                "state": "COMPLETED",
            })
            with patch.dict("os.environ", environment), \
                    patch("workers.application_form_review.analyze_application_form",
                          replay_parser), \
                    patch("workers.tasks.PublicCompanyClient", replay_client):
                duplicate = execute_operation(operation_id)
            self.assertEqual(
                duplicate, {"status": "ALREADY_CLAIMED_OR_CAPACITY"},
            )
            replay_parser.assert_not_called()
            replay_client.assert_not_called()
        self.assertEqual(self._audit_events(reopened, operation_id), events)
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING", "current_step": "PERSISTING",
                "progress": 99, "retry_count": 0,
            }),
            ("LEASE_RECOVERY", {
                "state": "QUEUED", "error": "LEASE_EXPIRED", "attempt_count": 1,
            }),
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 2}),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 2,
            }),
        ])

    def test_saved_receipt_checkpoint_refuses_later_generic_progress(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.applications).where(
                m.applications.c.id == self.application_id,
            ).values(target="REAL"))
        path = f"/profiles/fixture/applications/{self.application_id}/form-reviews"
        request_id = "cancel-008-progress-after-receipt"
        with TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            queued = client.post(path, json={"request_id": request_id})
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]

        claimed = claim(self.store, operation_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["attempt_count"], 1)
        # Genuine pre-receipt progress remains accepted and monotonic.
        self.assertTrue(record_running_operation_progress(
            self.store, operation_id, attempt_count=1,
            current_step="PERSISTING", progress=10,
        ))
        parser = Mock(return_value=deepcopy(SAFE_ANALYSIS))
        with patch("workers.application_form_review.analyze_application_form",
                   parser):
            committed = handle_form_review(
                self.store, claimed,
                fetch_html=lambda _url: (
                    "<form><input type='email' name='email'></form>"
                ),
                check=lambda: None,
            )
        self.assertEqual(committed["status"], "REVIEW_REQUIRED")
        self.assertEqual(parser.call_count, 1)

        with self.store.engine.connect() as connection:
            checkpointed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(checkpointed["state"], "RUNNING")
        self.assertEqual(checkpointed["attempt_count"], 1)
        self.assertEqual(checkpointed["current_step"], "FINALIZING")
        self.assertEqual(checkpointed["progress"], 95)
        self.assertFalse(checkpointed["cancel_requested"])
        self.assertIsNone(checkpointed["error"])
        self.assertIsNone(checkpointed["completed_at"])
        self.assertIsNotNone(checkpointed["lease_expires_at"])

        replay_fetch = Mock(side_effect=AssertionError("receipt replay must not fetch"))
        self.assertEqual(handle_form_review(
            self.store, claimed, fetch_html=replay_fetch, check=lambda: None,
        ), committed)
        replay_fetch.assert_not_called()
        self.assertEqual(parser.call_count, 1)
        events = self._audit_events(self.store, operation_id)
        self.assertEqual(len(events), 1)
        params = checkpointed["params"]
        self.assertEqual(events[0]["payload"], {
            "operation_id": operation_id,
            "request_id": params["request_id"],
            "input_fingerprint": params["input_fingerprint"],
            "profile_id": "fixture",
            "route_id": self.route_id,
            "provider": "greenhouse",
            "analysis": deepcopy(SAFE_ANALYSIS),
            "source_precedence": SOURCE_DATA_AVAILABLE,
            "ocr": None,
        })
        audit_before = self._operation_audit_events(self.store, operation_id)
        self.assertEqual(audit_before, [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING", "current_step": "PERSISTING",
                "progress": 10, "retry_count": 0,
            }),
        ])
        # Same-attempt generic progress requests after the saved receipt must
        # not demote the FINALIZING checkpoint or alter its monotonic progress.
        for step, progress in (
            ("PREPARING", 95), ("PERSISTING", 96), ("FINALIZING", 99),
        ):
            self.assertFalse(record_running_operation_progress(
                self.store, operation_id, attempt_count=1,
                current_step=step, progress=progress,
            ))
        # A stale/noncurrent attempt is fenced as well.
        self.assertFalse(record_running_operation_progress(
            self.store, operation_id, attempt_count=2,
            current_step="FINALIZING", progress=100,
        ))
        with self.store.engine.connect() as connection:
            preserved = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(preserved["state"], "RUNNING")
        self.assertEqual(preserved["attempt_count"], 1)
        self.assertEqual(preserved["current_step"], "FINALIZING")
        self.assertEqual(preserved["progress"], 95)
        self.assertEqual(
            self._operation_audit_events(self.store, operation_id), audit_before,
        )
        self.assertEqual(self._audit_events(self.store, operation_id), events)

        self._expire_lease(operation_id)
        reopened = self._reopen_store()
        self.assertEqual(recover_expired(reopened), 1)
        with reopened.engine.connect() as connection:
            completed = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
        self.assertEqual(completed["state"], "COMPLETED")
        self.assertIsNone(completed["error"])
        self.assertFalse(completed["cancel_requested"])
        self.assertEqual(completed["progress"], 100)
        self.assertEqual(completed["current_step"], "COMPLETED")
        self.assertEqual(completed["recovery_metadata"], {"action": "NONE"})
        self.assertEqual(completed["attempt_count"], 1)
        self.assertIsNone(completed["lease_expires_at"])
        self.assertIsNotNone(completed["completed_at"])
        self.assertEqual(self._operation_audit_events(reopened, operation_id), [
            ("OPERATION_ATTEMPT_STARTED", {"attempt_count": 1}),
            ("OPERATION_PROGRESS_UPDATED", {
                "state": "RUNNING", "current_step": "PERSISTING",
                "progress": 10, "retry_count": 0,
            }),
            ("LEASE_RECOVERY", {
                "state": "COMPLETED", "error": None, "attempt_count": 1,
            }),
        ])
        self.assertEqual(self._audit_events(reopened, operation_id), events)
        self.assertFalse(record_running_operation_progress(
            reopened, operation_id, attempt_count=1,
            current_step="PERSISTING", progress=99,
        ))
        with TestClient(create_app(
            reopened, self.origin, self.root, operation_mode="FIXTURE",
        )) as client:
            readback = client.get(f"{path}/{request_id}")
            self.assertEqual(readback.status_code, 200, readback.text)
            body = readback.json()
            self.assertEqual(body["state"], "COMPLETED")
            self.assertEqual(body["analysis"], deepcopy(SAFE_ANALYSIS))
            self.assertEqual(body["source_precedence"], SOURCE_DATA_AVAILABLE)
            self.assertIsNone(body["ocr"])
            latest = client.get(f"{path}/latest")
            self.assertEqual(latest.status_code, 200, latest.text)
            self.assertEqual(latest.json(), body)
        self.assertEqual(self._audit_events(reopened, operation_id), events)


if __name__ == "__main__":
    unittest.main()
