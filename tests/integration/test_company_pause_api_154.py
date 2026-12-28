"""Company-wide pause/resume API entry point (MJ-REQ-153, Refs #154).

Drives only the local TestClient and a synthetic HTTP transport; no real
provider requests are made.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import event, func, select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.audit_history import record_company_discovered, record_company_source_enrolled
from services.discovery.pause import (
    COMPANY_AUTOMATION_PAUSE_ACTION,
    company_pause_state,
    is_company_paused,
    paused_company_ids,
)
from services.discovery.sources.collect import configure_source
from services.discovery import scheduler as scheduler_module
from services.tracking.job_tasks import create_job_task
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


REMOTIVE_PAYLOAD = {
    "job-count": 1,
    "jobs": [{
        "id": 1001,
        "url": "https://remotive.com/remote-jobs/software-dev/senior-python-engineer-1001",
        "title": "Senior Python Engineer",
        "company_name": "Acme Cloud",
        "category": "Software Development",
        "tags": ["python"],
        "job_type": "full_time",
        "publication_date": "2026-10-01T12:00:00",
        "candidate_required_location": "USA Only",
        "salary": "",
        "description": "<p>Synthetic Python engineering role.</p>",
    }],
}


class CompanyPauseApi154Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-company-pause-api-154-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'company-pause-api.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.store.save_profile({
            **deepcopy(PROFILE),
            "id": "other",
            "name": "Other Synthetic Applicant",
            "email": "other@example.test",
            "facts": [dict(fact) for fact in PROFILE["facts"]],
            "answers": [dict(answer) for answer in PROFILE["answers"]],
        })
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="acme", name="Acme Synthetic", domain="acme.example",
            ))
            connection.execute(m.companies.insert().values(
                id="outsider", name="Outsider Synthetic", domain="outsider.example",
            ))
            record_company_discovered(connection, "fixture", "acme")
        self.client = self._new_client(self.store)
        self.addCleanup(self.client.close)

    def _new_client(self, store):
        return TestClient(create_app(
            store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))

    def _path(self, profile_id="fixture", company_id="acme"):
        return f"/profiles/{profile_id}/companies/{company_id}/pause"

    def _pause_events(self, store=None):
        with (store or self.store).engine.connect() as connection:
            return list(connection.execute(
                select(m.audit.c.entity_id, m.audit.c.action, m.audit.c.payload,
                       m.audit.c.timestamp)
                .where(m.audit.c.action == COMPANY_AUTOMATION_PAUSE_ACTION)
                .order_by(m.audit.c.timestamp, m.audit.c.id)
            ).mappings())

    def _operation_rows(self, kind="DISCOVER"):
        with self.store.engine.connect() as connection:
            return list(connection.execute(
                select(m.operations.c.id, m.operations.c.state, m.operations.c.error,
                       m.operations.c.attempt_count)
                .where(m.operations.c.kind == kind)
            ).mappings())

    def _count(self, table):
        with self.store.engine.connect() as connection:
            return int(connection.execute(
                select(func.count()).select_from(table)
            ).scalar_one())

    def test_paused_company_retains_manual_capture_and_due_reminder(self):
        payload = {
            "request_id": "company-pause-manual-154",
            "profile_id": "fixture",
            "title": "Synthetic analyst",
            "company": "Manual Control Company",
            "description": "Synthetic Python role",
            "reference_url": "https://example.test/jobs/manual-154",
        }
        captured = self.client.post("/jobs/manual", json=payload)
        self.assertEqual(captured.status_code, 201, captured.text)
        job = captured.json()["job"]
        with self.store.engine.begin() as connection:
            company_id = connection.execute(select(m.jobs.c.company_id).where(
                m.jobs.c.id == job["id"],
            )).scalar_one()
            record_company_discovered(connection, "fixture", company_id)

        task = create_job_task(self.store, "fixture", job["id"], "Review deadline",
                               "2026-10-01T16:55", "UTC", "company-pause-task")
        paused = self.client.put(self._path(company_id=company_id), json={
            "paused": True, "expected_revision": 0,
        })
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertTrue(paused.json()["paused"])

        replay = self.client.post("/jobs/manual", json=payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertFalse(replay.json()["created"])
        self.assertEqual(replay.json()["job"]["id"], job["id"])
        self.assertEqual(replay.json()["job"]["match"], job["match"])
        fetched = self.client.get(f"/jobs/{job['id']}", params={"profile_id": "fixture"})
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(fetched.json()["match"], job["match"])

        now = datetime(2026, 10, 1, 17, tzinfo=timezone.utc)
        with (patch.object(scheduler_module, "_job_task_reminder_cursor", None),
              patch.object(scheduler_module, "schedule_due_sources", return_value={}),
              patch.object(scheduler_module, "publish_scheduler_heartbeat")):
            first = scheduler_module.scheduler_tick(self.store, object(), at=now)
            second = scheduler_module.scheduler_tick(self.store, object(), at=now)
        reminders = first["job_task_reminders"]["profiles"][0]["pending"]
        self.assertEqual([row["task_id"] for row in reminders], [task["id"]])
        self.assertEqual(second["job_task_reminders"]["profiles"][0]["pending"], reminders)
        visible = self.client.get("/profiles/fixture/task-reminders")
        self.assertEqual(visible.status_code, 200, visible.text)
        self.assertEqual([row["reminder_id"] for row in visible.json()],
                         [reminders[0]["reminder_id"]])

        reopened = Store(self.url)
        try:
            with reopened.engine.connect() as connection:
                self.assertTrue(is_company_paused(connection, company_id))
            reopened_client = self._new_client(reopened)
            try:
                readback = reopened_client.get(f"/jobs/{job['id']}", params={"profile_id": "fixture"})
                self.assertEqual(readback.status_code, 200, readback.text)
                self.assertEqual(readback.json()["match"], job["match"])
                self.assertEqual(reopened_client.get("/profiles/fixture/task-reminders").json(),
                                 visible.json())
            finally:
                reopened_client.close()
        finally:
            reopened.engine.dispose()

    def test_pause_and_resume_persist_readback_and_fail_closed(self):
        initial = self.client.get(self._path())
        self.assertEqual(initial.status_code, 200, initial.text)
        self.assertEqual(initial.json(), {
            "profile_id": "fixture",
            "company_id": "acme",
            "paused": False,
            "revision": 0,
            "reason": None,
            "updated_at": None,
        })
        self.assertEqual(self._pause_events(), [])

        # Unknown profile, unassociated other profile, unknown company and an
        # existing company owned only by another profile all fail closed
        # without writing pause state.
        refusals = [
            ("get", self._path("missing", "acme"), None, "PROFILE_NOT_FOUND"),
            ("get", self._path("other", "acme"), None, "COMPANY_NOT_FOUND"),
            ("get", self._path("fixture", "missing-company"), None, "COMPANY_NOT_FOUND"),
            ("get", self._path("fixture", "outsider"), None, "COMPANY_NOT_FOUND"),
            ("put", self._path("missing", "acme"),
             {"paused": True, "expected_revision": 0}, "PROFILE_NOT_FOUND"),
            ("put", self._path("other", "acme"),
             {"paused": True, "reason": "Unauthorized", "expected_revision": 0},
             "COMPANY_NOT_FOUND"),
            ("put", self._path("fixture", "missing-company"),
             {"paused": True, "expected_revision": 0},
             "COMPANY_NOT_FOUND"),
            ("put", self._path("fixture", "outsider"),
             {"paused": True, "expected_revision": 0}, "COMPANY_NOT_FOUND"),
        ]
        for method, path, body, code in refusals:
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(
                    path, **({"json": body} if body is not None else {}),
                )
                self.assertEqual(response.status_code, 404, response.text)
                self.assertEqual(response.json(), {"detail": {"code": code}})
                self.assertEqual(self._pause_events(), [])

        paused = self.client.put(self._path(), json={
            "paused": True,
            "reason": "  Waiting on referral  ",
            "expected_revision": 0,
        })
        self.assertEqual(paused.status_code, 200, paused.text)
        paused_body = paused.json()
        self.assertEqual(paused_body["profile_id"], "fixture")
        self.assertEqual(paused_body["company_id"], "acme")
        self.assertIs(paused_body["paused"], True)
        self.assertEqual(paused_body["revision"], 1)
        self.assertEqual(paused_body["reason"], "Waiting on referral")
        self.assertTrue(paused_body["updated_at"])
        events = self._pause_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["entity_id"], "acme")
        self.assertEqual(event["payload"], {
            "company_id": "acme",
            "paused": True,
            "previous_paused": False,
            "revision": 1,
            "reason": "Waiting on referral",
            "updated_at": paused_body["updated_at"],
        })
        self.assertEqual(event["timestamp"], paused_body["updated_at"])

        # Reopen a fresh Store and service instance: both pause fields read back.
        self.client.close()
        reopened = Store(self.url)
        self.addCleanup(reopened.engine.dispose)
        with reopened.engine.connect() as connection:
            self.assertEqual(company_pause_state(connection, "acme"), {
                "company_id": "acme",
                "paused": True,
                "revision": 1,
                "reason": "Waiting on referral",
                "updated_at": paused_body["updated_at"],
            })
            self.assertTrue(is_company_paused(connection, "acme"))
            self.assertEqual(paused_company_ids(connection, ["acme", "outsider"]), {"acme"})
        self.client = self._new_client(reopened)
        readback = self.client.get(self._path())
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json(), paused_body)
        self.assertEqual(self.client.get(self._path("other", "acme")).json(),
                         {"detail": {"code": "COMPANY_NOT_FOUND"}})

        stale = self.client.put(self._path(), json={
            "paused": False,
            "expected_revision": 0,
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json(), {"detail": {"code": "COMPANY_PAUSE_REVISION_CONFLICT"}})
        self.assertIs(self.client.get(self._path()).json()["paused"], True)
        self.assertEqual(len(self._pause_events(reopened)), 1)

        invalid_cases = [
            ({"paused": True, "reason": "x" * 501, "expected_revision": 1},
             "COMPANY_PAUSE_REASON_INVALID"),
            ({"paused": True, "expected_revision": -1},
             "COMPANY_PAUSE_REVISION_INVALID"),
        ]
        for body, code in invalid_cases:
            with self.subTest(code=code):
                response = self.client.put(self._path(), json=body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json(), {"detail": {"code": code}})
        for invalid_body in (
                {"paused": "yes", "expected_revision": 1},
                {"paused": True},
                {"paused": True, "unknown": 1, "expected_revision": 1}):
            response = self.client.put(self._path(), json=invalid_body)
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(len(self._pause_events(reopened)), 1)

        resumed = self.client.put(self._path(), json={
            "paused": False,
            "reason": "  Referral closed  ",
            "expected_revision": 1,
        })
        self.assertEqual(resumed.status_code, 200, resumed.text)
        resumed_body = resumed.json()
        self.assertIs(resumed_body["paused"], False)
        self.assertEqual(resumed_body["revision"], 2)
        self.assertEqual(resumed_body["reason"], "Referral closed")
        events = self._pause_events(reopened)
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["payload"]["previous_paused"], True)
        self.assertIs(events[-1]["payload"]["paused"], False)
        self.assertEqual(events[-1]["payload"]["reason"], "Referral closed")

        # Reopen again: the resumed state and retained reason read back from the
        # fresh service/store without mutating source/job/application state.
        self.client.close()
        final_store = Store(self.url)
        self.addCleanup(final_store.engine.dispose)
        with final_store.engine.connect() as connection:
            self.assertEqual(company_pause_state(connection, "acme"), {
                "company_id": "acme",
                "paused": False,
                "revision": 2,
                "reason": "Referral closed",
                "updated_at": resumed_body["updated_at"],
            })
            self.assertFalse(is_company_paused(connection, "acme"))
            self.assertEqual(paused_company_ids(connection, ["acme", "outsider"]), set())
            self.assertEqual(int(connection.execute(
                select(func.count()).select_from(m.jobs)).scalar_one()), 0)
            self.assertEqual(int(connection.execute(
                select(func.count()).select_from(m.applications)).scalar_one()), 0)
        self.client = self._new_client(final_store)
        final = self.client.get(self._path())
        self.assertEqual(final.status_code, 200, final.text)
        self.assertEqual(final.json(), resumed_body)
        self.assertEqual(len(self._pause_events(final_store)), 2)

    def test_source_collect_pauses_then_resumes_without_duplicate_operation(self):
        source_id = configure_source(
            self.store, "default", provider="remotive",
            poll_interval=300, jitter_seconds=0,
        )
        with self.store.engine.begin() as connection:
            connection.execute(m.company_sources.insert().values(
                id="pause-source-link",
                company_id="acme",
                provider="remotive",
                tenant="default",
                endpoint="https://remotive.com/api/remote-jobs",
                discovered_automatically=False,
                origin="AUTO_DISCOVERED",
                career_url=None,
                search_url=None,
                feed_url=None,
                public_api_url=None,
                collection_strategy="API",
                confidence=0.9,
                enabled=True,
                priority="NORMAL",
                last_validation=None,
                last_success=None,
                collector_source_id=source_id,
            ))

        paused = self.client.put(self._path(), json={
            "paused": True,
            "reason": "Hold all Acme collection",
            "expected_revision": 0,
        })
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertIs(paused.json()["paused"], True)

        request = {"profile_id": "fixture", "request_id": "pause-collect-154"}
        queued = self.client.post(f"/sources/{source_id}/collect", json=request)
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        self.assertEqual(len(self._operation_rows()), 1)

        calls = []
        handler_requests = []

        def handler(request_object):
            calls.append(str(request_object.url))
            handler_requests.append(request_object)
            self.assertEqual(request_object.url.host, "remotive.com")
            self.assertEqual(request_object.url.path, "/api/remote-jobs")
            return httpx.Response(200, json=REMOTIVE_PAYLOAD)

        environment = {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root / "outputs"),
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        }

        def execute():
            with patch.dict(os.environ, environment), patch(
                    "services.discovery.sources.http_client.SourceTransport",
                    side_effect=lambda _check: httpx.MockTransport(handler)):
                return execute_operation(operation_id)

        deferred = execute()
        self.assertEqual(deferred["status"], "PAUSED", deferred)
        self.assertEqual(deferred["error"], "COMPANY_PAUSED")
        self.assertEqual(calls, [])
        self.assertEqual(handler_requests, [])
        rows = self._operation_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["state"], rows[0]["attempt_count"]),
                         (operation_id, "QUEUED", 0))
        self.assertEqual(self._count(m.jobs), 0)

        resumed = self.client.put(self._path(), json={
            "paused": False,
            "reason": "Release Acme collection",
            "expected_revision": 1,
        })
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertIs(resumed.json()["paused"], False)

        replay_queue = self.client.post(f"/sources/{source_id}/collect", json=request)
        self.assertEqual(replay_queue.status_code, 202, replay_queue.text)
        self.assertEqual(replay_queue.json()["operation_id"], operation_id)
        self.assertEqual(len(self._operation_rows()), 1)

        completed = execute()
        self.assertEqual(completed["status"], "COMPLETED", completed)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(handler_requests), 1)
        self.assertEqual(self._count(m.jobs), 1)
        rows = self._operation_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["state"]), (operation_id, "COMPLETED"))

        replay_queue = self.client.post(f"/sources/{source_id}/collect", json=request)
        self.assertEqual(replay_queue.status_code, 202, replay_queue.text)
        self.assertEqual(replay_queue.json()["operation_id"], operation_id)
        rows = self._operation_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["state"]), (operation_id, "COMPLETED"))

    def test_source_enrolled_ownership_and_bounded_primary_key_readback(self):
        with self.store.engine.begin() as connection:
            connection.execute(m.companies.insert().values(
                id="source-owned", name="Source Owned Synthetic",
                domain="source-owned.example",
            ))
            connection.execute(m.company_sources.insert().values(
                id="src-owned", company_id="source-owned", provider="json_feed",
                tenant="source-owned", endpoint="https://source-owned.example/jobs",
                discovered_automatically=False, origin="AUTO_DISCOVERED",
            ))
            record_company_source_enrolled(
                connection, "fixture", "source-owned", "src-owned",
            )
            connection.execute(m.audit.insert(), [
                {
                    "id": f"unrelated-company-audit-{index}",
                    "entity_id": f"other-{index % 7}",
                    "action": "COMPANY_DISCOVERED",
                    "payload": {"company_id": f"unrelated-company-{index}"},
                    "timestamp": "2026-10-01T00:00:00Z",
                }
                for index in range(500)
            ])

        path = self._path("fixture", "source-owned")
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get(self._path("other", "source-owned")).status_code, 404)

        statements = []

        def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        event.listen(self.store.engine, "before_cursor_execute", capture)
        try:
            started = time.monotonic()
            revision = 0
            for _ in range(8):
                readback = self.client.get(path)
                self.assertEqual(readback.status_code, 200, readback.text)
                paused = self.client.put(path, json={
                    "paused": True, "expected_revision": revision,
                })
                self.assertEqual(paused.status_code, 200, paused.text)
                revision = paused.json()["revision"]
                resumed = self.client.put(path, json={
                    "paused": False, "expected_revision": revision,
                })
                self.assertEqual(resumed.status_code, 200, resumed.text)
                revision = resumed.json()["revision"]
            elapsed = time.monotonic() - started
        finally:
            event.remove(self.store.engine, "before_cursor_execute", capture)

        rendered = "\n".join(statements).lower()
        self.assertIn("audit_events.id", rendered)
        self.assertNotIn("json_extract", rendered)
        self.assertLess(elapsed, 5.0, f"company pause readback took {elapsed:.3f}s")


if __name__ == "__main__":
    unittest.main()
