"""MJ-REQ-153: mid-run Discovery switch checkpoints keep auto-rescore safe."""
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
from services.discovery import matching as discovery_matching
from services.discovery.pause import (
    DiscoveryPaused,
    discovery_pause_reason,
    discovery_switch_pause_reason,
)
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim
from workers.tasks import execute_operation
import workers.tasks as worker_tasks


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


class DiscoveryRescoreMidrunPause154Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-rescore-midrun-")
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

    def add_profile(self, profile_id, name, email):
        other = copy.deepcopy(PROFILE)
        other.update(id=profile_id, name=name, email=email)
        other["preferences"] = {
            **(other.get("preferences") or {}),
            "automation_switches": switches_with(),
        }
        self.store.save_profile(other)

    def put_switches(self, profile_id="fixture", **overrides):
        current = self.client.get(f"/profiles/{profile_id}/automation-switches")
        self.assertEqual(current.status_code, 200, current.text)
        switches = {**current.json()["switches"], **overrides}
        response = self.client.put(
            f"/profiles/{profile_id}/automation-switches",
            json={"expected_version": current.json()["version"], "switches": switches},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def capture(self, request_id, profile_id="fixture", title="Synthetic capture"):
        response = self.client.post("/jobs/manual", json={
            "request_id": request_id,
            "profile_id": profile_id,
            "title": title,
            "company": "Synthetic Company",
            "description": "Python SQL synthetic role for mid-run pause coverage.",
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

    def audits(self, entity_id, action):
        with self.store.engine.connect() as connection:
            return [dict(row["payload"]) for row in connection.execute(select(
                m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == entity_id,
                m.audit.c.action == action,
            ).order_by(m.audit.c.id)).mappings()]

    def matches(self, profile_id="fixture"):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.matches).where(
                m.matches.c.profile_id == profile_id,
            ).order_by(m.matches.c.job_id)).mappings()]

    def run_worker(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def test_discovery_switch_helper_reads_only_bound_profile_switch(self):
        self.add_profile("other", "Other Synthetic", "other@example.test")
        with self.store.engine.connect() as connection:
            self.assertIsNone(discovery_switch_pause_reason(
                self.store, connection, "fixture", {"profile_ids": ["fixture"]},
            ))
            self.assertIsNone(discovery_switch_pause_reason(
                self.store, connection, "missing-profile", {},
            ))

        self.put_switches(discovery_enabled=False)
        with self.store.engine.connect() as connection:
            self.assertEqual(discovery_switch_pause_reason(
                self.store, connection, "fixture", {},
            ), "AUTOMATION_DISCOVERY_DISABLED")
            self.assertEqual(discovery_switch_pause_reason(
                self.store, connection, "other",
                {"profile_ids": ["other", "fixture"]},
            ), "AUTOMATION_DISCOVERY_DISABLED")
            self.assertIsNone(discovery_switch_pause_reason(
                self.store, connection, "other", {"profile_ids": ["other"]},
            ))

        # An unrelated switch off does not trip the Discovery switch helper.
        self.put_switches(profile_id="other", company_discovery_enabled=False)
        with self.store.engine.connect() as connection:
            self.assertIsNone(discovery_switch_pause_reason(
                self.store, connection, "other", {},
            ))

    def test_midrun_rescore_switch_off_requeues_safely_and_resumes_once(self):
        first = self.capture("midrun-first")
        second = self.capture("midrun-second")
        job_ids = [first["job"]["id"], second["job"]["id"]]
        saved_matches = self.matches()
        self.assertEqual(len(saved_matches), 2)

        admitted = self.queue_matches("midrun-rescore")
        operation_id = admitted["operation_id"]
        self.assertEqual(admitted["state"], "QUEUED")
        self.assertIn(operation_id, self.pending_ids())
        self.assertEqual(self.audits("fixture", "MATCHES_RECALCULATED"), [])

        original_recalculate = worker_tasks.recalculate
        paused_once = {"done": False}

        def pause_before_recalculate(store, profile_id, *args, **kwargs):
            if not paused_once["done"]:
                paused_once["done"] = True
                self.put_switches(discovery_enabled=False)
            return original_recalculate(store, profile_id, *args, **kwargs)

        with patch("workers.tasks.recalculate", side_effect=pause_before_recalculate):
            paused = self.run_worker(operation_id)

        self.assertTrue(paused_once["done"])
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], "AUTOMATION_DISCOVERY_DISABLED")
        row = self.operation(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"], row["current_step"]),
            ("QUEUED", "AUTOMATION_DISCOVERY_DISABLED", 1, "PAUSED"),
        )
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["next_attempt_at"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertEqual(self.matches(), saved_matches)
        self.assertEqual(self.audits("fixture", "MATCHES_RECALCULATED"), [])
        audit = self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["original_error"], "AUTOMATION_DISCOVERY_DISABLED")
        self.assertEqual(audit[0]["pause_reason"], "AUTOMATION_DISCOVERY_DISABLED")

        self.assertNotIn(operation_id, self.pending_ids())
        self.assertIsNone(claim(self.store, operation_id))
        replay = self.queue_matches("midrun-rescore")
        self.assertEqual(replay, {"operation_id": operation_id, "state": "QUEUED"})
        for job_id in job_ids:
            readback = self.client.get(
                f"/jobs/{job_id}", params={"profile_id": "fixture"},
            )
            self.assertEqual(readback.status_code, 200, readback.text)
            self.assertEqual(
                readback.json()["match"]["score"],
                next(match["score"] for match in saved_matches if match["job_id"] == job_id),
            )

        self.put_switches(discovery_enabled=True)
        self.assertIn(operation_id, self.pending_ids())
        completed = self.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"], row["error"]),
                         ("COMPLETED", 2, None))
        self.assertEqual(len(self.matches()), 2)
        self.assertEqual(len(self.audits("fixture", "MATCHES_RECALCULATED")), 1)
        self.assertNotIn(operation_id, self.pending_ids())

    def test_midrun_rescore_switch_off_between_jobs_rolls_back_partial_scoring(self):
        self.capture("midrun-rollback-a")
        self.capture("midrun-rollback-b")
        saved_matches = self.matches()
        self.assertEqual(len(saved_matches), 2)
        operation_id = self.queue_matches("midrun-rollback")["operation_id"]

        original_score = discovery_matching.score_ordinary_match
        real_pause = worker_tasks.discovery_pause_reason
        marker = {"paused": False}

        def score_then_pause(*args, **kwargs):
            result = original_score(*args, **kwargs)
            marker["paused"] = True
            return result

        def switch_pause(store, connection, kind, entity_id, params):
            if marker["paused"]:
                return "AUTOMATION_DISCOVERY_DISABLED"
            return real_pause(store, connection, kind, entity_id, params)

        with patch(
            "services.discovery.matching.score_ordinary_match",
            side_effect=score_then_pause,
        ), patch(
            "workers.tasks.discovery_pause_reason",
            side_effect=switch_pause,
        ):
            paused = self.run_worker(operation_id)

        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error_category"], "AUTOMATION_DISCOVERY_DISABLED")
        row = self.operation(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", "AUTOMATION_DISCOVERY_DISABLED", 1),
        )
        self.assertEqual(self.matches(), saved_matches)
        self.assertEqual(self.audits("fixture", "MATCHES_RECALCULATED"), [])

        self.put_switches(discovery_enabled=False)
        self.assertNotIn(operation_id, self.pending_ids())
        self.assertIsNone(claim(self.store, operation_id))
        self.put_switches(discovery_enabled=True)
        completed = self.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))
        self.assertEqual(len(self.matches()), 2)
        self.assertEqual(len(self.audits("fixture", "MATCHES_RECALCULATED")), 1)

    def test_switch_off_after_rescore_commit_does_not_replay(self):
        self.capture("rescore-commit-job")
        operation_id = self.queue_matches("rescore-commit")["operation_id"]
        recalculate = worker_tasks.recalculate

        def pause_after_commit(*args, **kwargs):
            recalculate(*args, **kwargs)
            self.assertEqual(self.operation(operation_id)["state"], "RUNNING")
            self.assertEqual(len(self.matches()), 1)
            self.assertEqual(len(self.audits("fixture", "MATCHES_RECALCULATED")), 1)
            self.put_switches(discovery_enabled=False)

        with patch("workers.tasks.recalculate", side_effect=pause_after_commit):
            result = self.run_worker(operation_id)

        self.assertEqual(result["status"], "COMPLETED", result)
        committed_matches = self.matches()
        self.assertEqual(self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE"), [])
        self.put_switches(discovery_enabled=True)
        self.assertNotIn(operation_id, self.pending_ids())
        self.assertEqual(self.queue_matches("rescore-commit"), {
            "operation_id": operation_id, "state": "COMPLETED",
        })
        self.assertEqual(self.run_worker(operation_id)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(self.operation(operation_id)["attempt_count"], 1)
        self.assertEqual(self.matches(), committed_matches)
        self.assertEqual(len(self.audits("fixture", "MATCHES_RECALCULATED")), 1)

    def test_switch_on_after_rescore_rollback_remains_eligible_for_resume(self):
        self.capture("rescore-fast-resume-job")
        previous_matches = self.matches()
        operation_id = self.queue_matches("rescore-fast-resume")["operation_id"]
        recalculate = worker_tasks.recalculate

        def resume_after_rollback(*args, **kwargs):
            self.put_switches(discovery_enabled=False)
            try:
                recalculate(*args, **kwargs)
            except DiscoveryPaused as failure:
                self.assertEqual(failure.code, "AUTOMATION_DISCOVERY_DISABLED")
                self.assertEqual(self.operation(operation_id)["state"], "RUNNING")
                self.assertEqual(self.matches(), previous_matches)
                self.assertEqual(self.audits("fixture", "MATCHES_RECALCULATED"), [])
                self.put_switches(discovery_enabled=True)
                raise

        with patch("workers.tasks.recalculate", side_effect=resume_after_rollback):
            result = self.run_worker(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["error"], row["attempt_count"], row["retry_count"]),
                         ("QUEUED", "AUTOMATION_DISCOVERY_DISABLED", 1, 0))
        self.assertIn(operation_id, self.pending_ids())
        self.assertEqual(self.queue_matches("rescore-fast-resume"), {
            "operation_id": operation_id, "state": "QUEUED",
        })
        self.assertEqual(self.run_worker(operation_id)["status"], "COMPLETED")
        self.assertEqual(self.operation(operation_id)["attempt_count"], 2)
        self.assertEqual(len(self.audits("fixture", "MATCHES_RECALCULATED")), 1)
        self.assertEqual(self.audits(operation_id, "OPERATION_DEAD_LETTERED"), [])

    def test_empty_rescore_honors_switch_pause_before_committing_its_audit(self):
        operation_id = self.queue_matches("empty-rescore")["operation_id"]
        recalculate = worker_tasks.recalculate

        def pause_before_transaction(*args, **kwargs):
            self.put_switches(discovery_enabled=False)
            return recalculate(*args, **kwargs)

        with patch("workers.tasks.recalculate", side_effect=pause_before_transaction):
            result = self.run_worker(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(self.audits("fixture", "MATCHES_RECALCULATED"), [])
        self.assertNotIn(operation_id, self.pending_ids())
        self.put_switches(discovery_enabled=True)
        self.assertEqual(self.run_worker(operation_id)["status"], "COMPLETED")
        self.assertEqual(len(self.audits("fixture", "MATCHES_RECALCULATED")), 1)

    def test_auto_rescore_keeps_existing_check_only_recalculate_contract(self):
        self.capture("strict-contract-job")
        operation_id = self.queue_matches("strict-contract")["operation_id"]
        original_recalculate = worker_tasks.recalculate
        calls = []

        def strict_recalculate(store, profile_id, *, check):
            calls.append(profile_id)
            self.put_switches(discovery_enabled=False)
            return original_recalculate(store, profile_id, check=check)

        with patch("workers.tasks.recalculate", side_effect=strict_recalculate):
            result = self.run_worker(operation_id)

        self.assertEqual(calls, ["fixture"])
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error_category"], "AUTOMATION_DISCOVERY_DISABLED")
        self.assertEqual(self.audits("fixture", "MATCHES_RECALCULATED"), [])
        self.put_switches(discovery_enabled=True)
        self.assertEqual(self.run_worker(operation_id)["status"], "COMPLETED")

    def test_admitted_source_discovery_keeps_its_existing_runtime_policy(self):
        source_id = configure_source(self.store, "synthetic-source", poll_interval=300, jitter_seconds=0)
        operation_id = enqueue_operation(self.store, "DISCOVER", "fixture", {"source_id": source_id})

        def collect_with_switch_change(*args, check, **kwargs):
            self.put_switches(discovery_enabled=False)
            check()
            return {"jobs_seen": 0}

        with patch("workers.tasks.collect_source", side_effect=collect_with_switch_change) as collect:
            result = self.run_worker(operation_id)

        collect.assert_called_once()
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.operation(operation_id)["attempt_count"], 1)
        self.assertEqual(self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE"), [])

    def test_manual_capture_immediate_and_claim_replay_switches_independent(self):
        self.add_profile("other", "Other Synthetic", "other@example.test")
        switches = self.put_switches(discovery_enabled=False)["switches"]
        self.assertIs(switches["discovery_enabled"], False)
        self.assertIs(switches["company_discovery_enabled"], True)
        self.assertIs(switches["application_prep_enabled"], True)
        self.assertIs(switches["document_generation_enabled"], True)
        self.assertIs(switches["ai_processing_enabled"], False)
        self.assertIs(switches["auto_submit_enabled"], False)
        other_switches = self.client.get(
            "/profiles/other/automation-switches",
        ).json()["switches"]
        self.assertEqual(other_switches, switches_with())

        captured = self.capture("paused-capture")
        job = captured["job"]
        self.assertTrue(captured["created"])
        self.assertIsNotNone(job["match"])
        readback = self.client.get(f"/jobs/{job['id']}", params={"profile_id": "fixture"})
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertEqual(readback.json()["match"], job["match"])

        replay_capture = self.client.post("/jobs/manual", json={
            "request_id": "paused-capture",
            "profile_id": "fixture",
            "title": "Synthetic capture",
            "company": "Synthetic Company",
            "description": "Python SQL synthetic role for mid-run pause coverage.",
            "reference_url": "https://jobs.example.test/paused-capture",
            "application_url": "https://apply.example.test/paused-capture",
            "source_details": {},
        })
        self.assertEqual(replay_capture.status_code, 200, replay_capture.text)
        self.assertFalse(replay_capture.json()["created"])
        self.assertEqual(replay_capture.json()["job"]["match"], job["match"])
        self.assertEqual(len(self.matches()), 1)

        admitted = self.queue_matches("paused-rescore")
        operation_id = admitted["operation_id"]
        self.assertEqual(admitted["state"], "QUEUED")
        self.assertNotIn(operation_id, self.pending_ids())
        self.assertIsNone(claim(self.store, operation_id))
        self.assertEqual(
            self.queue_matches("paused-rescore"),
            {"operation_id": operation_id, "state": "QUEUED"},
        )

        other_capture = self.capture(
            "other-capture", profile_id="other", title="Other synthetic role",
        )
        self.assertIsNotNone(other_capture["job"]["match"])
        other_operation = self.queue_matches(
            "other-rescore", profile_id="other",
        )["operation_id"]
        self.assertIn(other_operation, self.pending_ids())
        self.assertNotIn(operation_id, self.pending_ids())
        other_result = self.run_worker(other_operation)
        self.assertEqual(other_result["status"], "COMPLETED", other_result)
        self.assertEqual(self.operation(other_operation)["state"], "COMPLETED")
        self.assertNotIn(operation_id, self.pending_ids())
        self.assertIsNone(claim(self.store, operation_id))

        resumed_switches = self.put_switches(discovery_enabled=True)["switches"]
        self.assertIs(resumed_switches["discovery_enabled"], True)
        self.assertIs(resumed_switches["company_discovery_enabled"], True)
        self.assertIs(resumed_switches["application_prep_enabled"], True)
        self.assertEqual(
            self.client.get("/profiles/other/automation-switches").json()["switches"],
            switches_with(),
        )
        self.assertIn(operation_id, self.pending_ids())
        self.assertEqual(
            self.queue_matches("paused-rescore"),
            {"operation_id": operation_id, "state": "QUEUED"},
        )
        completed = self.run_worker(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 1))


if __name__ == "__main__":
    unittest.main()
