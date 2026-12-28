"""Native pause/capture transition: paused rescoring stays out of dispatch and reads back."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE
from workers.dispatch import _pending_operations
from workers.operations import claim
from workers.tasks import execute_operation


DEFAULT_SWITCHES = {
    "discovery_enabled": True,
    "company_discovery_enabled": True,
    "ai_processing_enabled": False,
    "document_generation_enabled": True,
    "application_prep_enabled": True,
    "auto_submit_enabled": False,
}


def switches_with(**overrides):
    return {**DEFAULT_SWITCHES, **overrides}


def put_switches(client, profile_id="fixture", **overrides):
    current = client.get(f"/profiles/{profile_id}/automation-switches")
    assert current.status_code == 200, current.text
    response = client.put(
        f"/profiles/{profile_id}/automation-switches",
        json={
            "expected_version": current.json()["version"],
            "switches": switches_with(**overrides),
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


class ManualCapturePauseDispatch154Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-capture-pause-dispatch-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        profile = copy.deepcopy(PROFILE)
        profile["preferences"] = {
            **(profile.get("preferences") or {}),
            "automation_switches": switches_with(),
        }
        self.store.save_profile(profile)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)

    def capture(self, request_id, profile_id="fixture", title="Synthetic capture"):
        response = self.client.post("/jobs/manual", json={
            "request_id": request_id,
            "profile_id": profile_id,
            "title": title,
            "company": "Synthetic Company",
            "description": "Python SQL synthetic role for pause transition coverage.",
            "reference_url": f"https://jobs.example.test/{request_id}",
            "application_url": f"https://apply.example.test/{request_id}",
            "source_details": {},
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def queue_matches(self, request_id, profile_id="fixture"):
        response = self.client.post("/matches", json={
            "profile_id": profile_id, "request_id": request_id,
        })
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def pending_ids(self):
        with self.store.engine.connect() as connection:
            return {row["id"] for row in _pending_operations(connection)}

    def operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()

    def run_worker(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def assert_saved_capture_reads_back(self, job_id, expected_match):
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)
        readback = self.client.get(f"/jobs/{job_id}", params={"profile_id": "fixture"})
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["match"], expected_match)

    def test_pause_after_rescore_admission_holds_dispatch_and_preserves_capture_readback(self):
        captured = self.capture("capture-before-pause")
        job = captured["job"]
        saved_match = job["match"]
        self.assertIsNotNone(saved_match)
        admitted = self.queue_matches("rescore-before-pause")
        operation_id = admitted["operation_id"]
        self.assertEqual(admitted["state"], "QUEUED")
        self.assertIn(operation_id, self.pending_ids())

        paused = put_switches(self.client, discovery_enabled=False)
        self.assertIs(paused["switches"]["discovery_enabled"], False)
        self.assert_saved_capture_reads_back(job["id"], saved_match)

        self.assertNotIn(operation_id, self.pending_ids())
        row = self.operation(operation_id)
        self.assertEqual((row["kind"], row["state"], row["attempt_count"]),
                         ("DISCOVER", "QUEUED", 0))
        self.assertIsNone(claim(self.store, operation_id))
        paused_outcome = self.run_worker(operation_id)
        self.assertEqual(paused_outcome["status"], "PAUSED", paused_outcome)
        self.assertEqual(paused_outcome["error"], "AUTOMATION_DISCOVERY_DISABLED")
        self.assertNotIn(operation_id, self.pending_ids())
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))
        readback = self.client.get(f"/jobs/{job['id']}", params={"profile_id": "fixture"})
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["match"], saved_match)

        resumed = put_switches(self.client, discovery_enabled=True)
        self.assertIs(resumed["switches"]["discovery_enabled"], True)
        self.assertIn(operation_id, self.pending_ids())
        resumed_outcome = self.run_worker(operation_id)
        self.assertEqual(resumed_outcome["status"], "COMPLETED", resumed_outcome)
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 1))
        self.assertNotIn(operation_id, self.pending_ids())

    def test_paused_capture_saves_scored_readback_while_other_profile_dispatch_is_unchanged(self):
        other = copy.deepcopy(PROFILE)
        other["id"] = "other"
        other["name"] = "Other Synthetic"
        other["email"] = "other@example.test"
        other["preferences"] = {
            **(other.get("preferences") or {}),
            "automation_switches": switches_with(),
        }
        self.store.save_profile(other)
        put_switches(self.client, profile_id="fixture", discovery_enabled=False)

        paused_capture = self.capture("capture-while-paused")
        paused_job = paused_capture["job"]
        self.assertIsNotNone(paused_job["match"])
        readback = self.client.get(f"/jobs/{paused_job['id']}", params={"profile_id": "fixture"})
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["match"], paused_job["match"])
        paused_operation = self.queue_matches("paused-profile-rescore")["operation_id"]
        self.assertNotIn(paused_operation, self.pending_ids())

        other_capture = self.capture("other-profile-capture", profile_id="other")
        self.assertIsNotNone(other_capture["job"]["match"])
        other_operation = self.queue_matches(
            "other-profile-rescore", profile_id="other",
        )["operation_id"]
        self.assertIn(other_operation, self.pending_ids())
        self.assertNotIn(paused_operation, self.pending_ids())

    def test_pause_hold_and_resume_survive_store_and_client_reopen(self):
        captured = self.capture("capture-reopen")
        saved_match = captured["job"]["match"]
        self.assertIsNotNone(saved_match)
        operation_id = self.queue_matches("rescore-reopen")["operation_id"]
        put_switches(self.client, discovery_enabled=False)
        self.assertNotIn(operation_id, self.pending_ids())

        self.assert_saved_capture_reads_back(captured["job"]["id"], saved_match)
        saved_switches = self.client.get("/profiles/fixture/automation-switches")
        self.assertEqual(saved_switches.status_code, 200, saved_switches.text)
        self.assertIs(saved_switches.json()["switches"]["discovery_enabled"], False)
        self.assertNotIn(operation_id, self.pending_ids())
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))

        put_switches(self.client, discovery_enabled=True)
        self.assertIn(operation_id, self.pending_ids())
        outcome = self.run_worker(operation_id)
        self.assertEqual(outcome["status"], "COMPLETED", outcome)
        self.assertNotIn(operation_id, self.pending_ids())


if __name__ == "__main__":
    unittest.main()
