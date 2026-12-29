"""MJ-REQ-152: queued switch-gated work re-checks the profile switch at execution time."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.public_client import PublicCompanyClient
from services.discovery.matching import recalculate
from services.discovery.pipeline import discover
from tests.integration.test_company_monitoring_recovery import MonitoringFixture
from tests.integration.test_spine import PROFILE
from workers.dispatch import _pending_operations, dispatch_pending, enqueue_operation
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


def save_switches(store, **overrides):
    profile = copy.deepcopy(PROFILE)
    profile["preferences"] = {
        **(profile.get("preferences") or {}),
        "automation_switches": switches_with(**overrides),
    }
    store.save_profile(profile)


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


class QueuedAiExecutionSwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-ai-execution-switch-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        profile = copy.deepcopy(PROFILE)
        profile["preferences"] = {
            "automation_switches": switches_with(ai_processing_enabled=True),
        }
        self.store.save_profile(profile)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)
        response = self.client.post("/jobs/manual", json={
            "request_id": "automation-switch-ai-job",
            "title": "Infrastructure engineer",
            "company": "Synthetic Company",
            "description": "Python SQL synthetic private sentinel.",
            "reference_url": "https://jobs.example.test/automation-switch",
            "application_url": "https://apply.example.test/automation-switch",
            "source_details": {},
        })
        self.assertEqual(response.status_code, 201, response.text)
        recalculate(self.store, "fixture")
        with self.store.engine.begin() as connection:
            connection.execute(
                m.matches.update().where(m.matches.c.profile_id == "fixture").values(score=99)
            )
        self.store.save_ai_task_settings(
            "fixture", {"job_scoring": {"provider": "ollama", "model": "fixture"}},
        )

    def test_queued_ai_evaluation_pauses_when_ai_processing_turns_off(self):
        queued = self.client.post(
            "/profiles/fixture/ai-cost-plan/evaluate/queued",
            json={"request_id": "automation-ai-intent-0001"},
        )
        self.assertEqual(queued.status_code, 202, queued.text)
        operation_id = queued.json()["operation_id"]
        put_switches(self.client, ai_processing_enabled=False)

        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch(
            "services.ai.durable_evaluation.AITaskRouter",
            side_effect=AssertionError("provider must not be called after switch OFF"),
        ):
            result = execute_operation(operation_id)

        # The durable per-queue pause gate leaves AI work queued and resumable
        # while still refusing any provider work after the switch turns OFF.
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "AUTOMATION_AI_PROCESSING_DISABLED")
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(row["state"], "QUEUED")
        self.assertEqual(self.store.ai_evaluation_history("fixture"), [])


class QueuedPrepareExecutionSwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-prepare-execution-switch-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.server = fixture_server()
        self.origin = self.server.__enter__()
        self.addCleanup(self.server.__exit__, None, None, None)
        discover(self.store, self.origin, "fixture")
        self.job = next(job for job in self.store.jobs() if job["requisition"] == "B")
        self.client = TestClient(create_app(
            self.store, self.origin, self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def queue_prepare(self, request_id):
        response = self.client.post("/applications", json={
            "profile_id": "fixture",
            "job_id": self.job["id"],
            "request_id": request_id,
        })
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()["operation_id"]

    def run_worker(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def assert_paused_without_documents(self, operation_id, result, expected_code):
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], expected_code)
        self.assertEqual(self.store.count("applications"), 0)
        self.assertEqual(self.store.count("documents"), 0)
        self.assertEqual(list(self.root.glob("*/resume.pdf")), [])
        with self.store.engine.connect() as connection:
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(row["state"], "QUEUED")

    def test_queued_prepare_pauses_when_application_prep_turns_off(self):
        operation_id = self.queue_prepare("automation-prep-intent-0001")
        put_switches(self.client, application_prep_enabled=False)

        result = self.run_worker(operation_id)

        self.assert_paused_without_documents(
            operation_id, result, "AUTOMATION_APPLICATION_PREP_DISABLED",
        )

    def test_queued_prepare_pauses_when_document_generation_turns_off(self):
        operation_id = self.queue_prepare("automation-prep-intent-0002")
        put_switches(self.client, document_generation_enabled=False)

        result = self.run_worker(operation_id)

        self.assert_paused_without_documents(
            operation_id, result, "AUTOMATION_DOCUMENT_GENERATION_DISABLED",
        )


class RestartedQueueSwitchCase(unittest.TestCase):
    def pending(self):
        with self.store.engine.connect() as connection:
            return {row["id"] for row in _pending_operations(connection)}

    def operation(self, operation_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()

    def restart_and_requeue_once(self, operation_id, switch):
        before = self.operation(operation_id)
        self.assertEqual((before["state"], before["attempt_count"]), ("QUEUED", 0))
        self.client.close()
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.addCleanup(self.store.engine.dispose)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)
        saved = self.client.get("/profiles/fixture/automation-switches")
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertIs(saved.json()["switches"][switch], False)
        self.assertEqual(self.operation(operation_id), before)
        self.assertNotIn(operation_id, self.pending())

        # The original RQ delivery returned PAUSED. Its finished job still
        # exists until the dispatcher replaces it with the resumed delivery.
        finished = Mock()
        finished.get_status.return_value = "finished"
        jobs = {operation_id: finished}
        finished.delete.side_effect = lambda: jobs.pop(operation_id)

        def record_delivery(task, delivered_id, *, job_id, **options):
            self.assertEqual(task, "workers.tasks.execute_operation")
            self.assertEqual(delivered_id, operation_id)
            self.assertEqual(job_id, operation_id)
            self.assertNotIn(job_id, jobs)
            jobs[job_id] = Mock()
            jobs[job_id].get_status.return_value = "queued"

        def tick(expected):
            self.assertEqual(dispatch_pending(self.store, "redis://fixture/0"),
                             {"status": "DISPATCHED", "count": expected})

        with (
            patch("workers.dispatch.Redis"),
            patch("workers.dispatch.Job.fetch", side_effect=lambda key, connection: jobs[key]) as fetch,
            patch("workers.dispatch.Queue") as queue,
        ):
            enqueue = queue.return_value.enqueue
            enqueue.side_effect = record_delivery
            tick(0)
            fetch.assert_not_called()
            enqueue.assert_not_called()
            put_switches(self.client, **{switch: True})
            tick(1)
            finished.delete.assert_called_once_with()
            put_switches(self.client, **{switch: True})
            self.assertIn(operation_id, self.pending())
            tick(0)
            enqueue.assert_called_once()
        queued = self.operation(operation_id)
        self.assertEqual((queued["state"], queued["attempt_count"]), ("QUEUED", 0))
        self.assertEqual(queued["params"], before["params"])

    def assert_completed_once(self, operation_id):
        row = self.operation(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 1))
        self.assertNotIn(operation_id, self.pending())


class QueuedDocumentExecutionSwitchTests(RestartedQueueSwitchCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-doc-execution-switch-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'test.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        save_switches(self.store, document_generation_enabled=True)
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)

    def execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }):
            return execute_operation(operation_id)

    def set_document_generation(self, enabled):
        put_switches(self.client, document_generation_enabled=enabled)

    def test_queued_resume_extraction_blocks_when_document_generation_is_off(self):
        operation_id = enqueue_operation(
            self.store, "RESUME_EXTRACT_QUEUED", "resume-automation-switch", {
                "profile_id": "fixture",
                "resume_id": "resume-automation-switch",
                "resume_sha256": "a" * 64,
                "request_id": "automation-extract-intent-0001",
                "extractor_version": 1,
            },
        )
        self.set_document_generation(False)
        self.assertNotIn(operation_id, self.pending())
        with patch(
            "workers.tasks.extract_for_operation",
            side_effect=AssertionError("extraction must not run while switch is OFF"),
        ) as extract:
            result = self.execute(operation_id)
        self.assertEqual(result["status"], "PAUSED", result)
        extract.assert_not_called()

        self.restart_and_requeue_once(operation_id, "document_generation_enabled")
        with patch("workers.tasks.extract_for_operation", return_value={"result": "extracted"}) as extract, \
                patch("workers.tasks.persist_result") as persist:
            result = self.execute(operation_id)
            self.assertEqual(result["status"], "COMPLETED", result)
            extract.assert_called_once()
            persist.assert_called_once()
        self.assertEqual(self.execute(operation_id)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assert_completed_once(operation_id)
        self.assertEqual(self.store.count("resume_extraction_results"), 0)

    def test_queued_uploaded_comparison_blocks_when_document_generation_is_off(self):
        operation_id = enqueue_operation(
            self.store, "UPLOADED_RESUME_COMPARE_QUEUED", "application-automation-switch", {
                "profile_id": "fixture",
                "application_id": "application-automation-switch",
                "base_revision_id": "base-revision",
                "base_version": 1,
                "upload_id": "upload-automation-switch",
                "upload_sha256": "b" * 64,
                "tailored_document_id": "tailored-document",
                "target_version": 1,
                "target_sha256": "c" * 64,
                "target_profile_version": "d" * 64,
                "comparator_version": 1,
                "request_id": "automation-compare-intent-0001",
                "queued_at": "2026-12-23T00:00:00+00:00",
            },
        )
        self.set_document_generation(False)
        self.assertNotIn(operation_id, self.pending())
        with patch(
            "workers.tasks.compare_for_operation",
            side_effect=AssertionError("comparison must not run while switch is OFF"),
        ) as compare:
            result = self.execute(operation_id)
        self.assertEqual(result["status"], "PAUSED", result)
        compare.assert_not_called()

        self.restart_and_requeue_once(operation_id, "document_generation_enabled")
        with patch("workers.tasks.compare_for_operation", return_value={"result": "compared"}) as compare, \
                patch("workers.tasks.complete_result", return_value=True) as complete:
            result = self.execute(operation_id)
            self.assertEqual(result["status"], "COMPLETED", result)
            compare.assert_called_once()
            complete.assert_called_once()
        self.assertEqual(self.execute(operation_id)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assert_completed_once(operation_id)
        self.assertEqual(self.store.count("uploaded_comparison_results"), 0)


class QueuedCompanyMonitoringSwitchTests(RestartedQueueSwitchCase):
    def setUp(self):
        self.fixture = MonitoringFixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.store
        self.root = self.fixture.root
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.fixture.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)

    def set_company_discovery(self, enabled):
        put_switches(self.client, company_discovery_enabled=enabled)

    def test_queued_company_refresh_pauses_and_resumes_same_operation(self):
        self.fixture.configure()
        from services.company_discovery.monitoring import schedule_company_sources
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 1)
        operation_id = scheduled[0]["operation_id"]
        self.set_company_discovery(False)
        self.assertNotIn(operation_id, self.pending())

        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("monitoring must not fetch after switch OFF"),
        ) as fetch:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "AUTOMATION_COMPANY_DISCOVERY_DISABLED")
        fetch.assert_not_called()
        self.assertEqual(self.store.count("source_quality_observations"), 0)
        self.assertIsNone(self.fixture.monitor()["completed_operation_id"])

        self.restart_and_requeue_once(operation_id, "company_discovery_enabled")
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self.fixture.fetch,
        ) as resumed_fetch:
            resumed = execute_operation(operation_id)
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertTrue(resumed_fetch.called)
        with patch.dict(os.environ, self.fixture.env):
            self.assertEqual(execute_operation(operation_id)["status"],
                             "ALREADY_CLAIMED_OR_CAPACITY")
        self.assert_completed_once(operation_id)

    def queued_automatic_rediscovery(self):
        self.fixture.configure()
        self.fixture.pages["/careers"] = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
        )
        from services.company_discovery.monitoring import schedule_company_sources
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 1)
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", self.fixture.fetch,
        ):
            refresh_result = execute_operation(scheduled[0]["operation_id"])
        self.assertEqual(refresh_result["status"], "BLOCKED", refresh_result)
        monitor = self.fixture.monitor()
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        operation_id = monitor["rediscovery_operation_id"]
        self.assertIsNotNone(operation_id)
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")
        self.assertIsNone(operation["params"].get("profile_id"))
        self.assertEqual(operation["params"].get("profile_ids"), ["fixture"])
        return operation_id

    def assert_automatic_rediscovery_fails_closed(self, operation_id):
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("automatic rediscovery must not fetch without a profile binding"),
        ) as fetch:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "AUTOMATION_COMPANY_DISCOVERY_DISABLED")
        fetch.assert_not_called()
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["error"], "AUTOMATION_COMPANY_DISCOVERY_DISABLED")

    def test_automatic_rediscovery_runs_with_company_discovery_switch_on(self):
        operation_id = self.queued_automatic_rediscovery()
        self.fixture.pages["/careers"] = (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        )

        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self.fixture.fetch,
        ) as fetch:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertTrue(fetch.called)

    def test_automatic_rediscovery_blocks_when_company_discovery_switch_is_off(self):
        operation_id = self.queued_automatic_rediscovery()
        self.set_company_discovery(False)
        self.assertNotIn(operation_id, self.pending())
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("automatic rediscovery must not fetch while switch is OFF"),
        ) as fetch:
            paused = execute_operation(operation_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        fetch.assert_not_called()

        self.restart_and_requeue_once(operation_id, "company_discovery_enabled")
        self.fixture.pages["/careers"] = (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        )
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self.fixture.fetch,
        ) as resumed_fetch:
            resumed = execute_operation(operation_id)
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertTrue(resumed_fetch.called)
        with patch.dict(os.environ, self.fixture.env):
            self.assertEqual(execute_operation(operation_id)["status"],
                             "ALREADY_CLAIMED_OR_CAPACITY")
        self.assert_completed_once(operation_id)

    def test_unattributed_company_discovery_fails_closed_before_egress(self):
        save_switches(self.store, company_discovery_enabled=True)
        operation_id = enqueue_operation(
            self.store, "COMPANY_DISCOVER", "company-unattributed", {
                "candidate": {
                    "company_name": "Unattributed Employer",
                    "company_website": "https://employer.example/careers",
                },
                "fetch_mode": "PUBLIC_HTTPS",
                "trigger_reason": "KNOWN_SOURCE_BROKEN",
                "profile_id": None,
            },
        )

        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("unattributed discovery must not fetch"),
        ) as fetch:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "AUTOMATION_COMPANY_DISCOVERY_DISABLED")
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
