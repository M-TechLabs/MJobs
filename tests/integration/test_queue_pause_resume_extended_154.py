"""MJ-REQ-153 durable pause/resume for document-worker and company queues."""
from __future__ import annotations

from copy import deepcopy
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
from services.automation.queue_pause import queue_pause_reason
from services.company_discovery.monitoring import schedule_company_sources
from services.company_discovery.public_client import PublicCompanyClient
from tests.integration.test_company_monitoring_recovery import MonitoringFixture
from tests.integration.test_spine import PROFILE
from workers import tasks as worker_tasks
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim


DOC_GEN_OFF = "AUTOMATION_DOCUMENT_GENERATION_DISABLED"
COMPANY_OFF = "AUTOMATION_COMPANY_DISCOVERY_DISABLED"


class QueuePauseDocumentWorkerKindsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-queue-pause-doc-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'document.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _set_switches(self, **overrides):
        current = self.client.get("/profiles/fixture/automation-switches")
        self.assertEqual(current.status_code, 200, current.text)
        current = current.json()
        saved = self.client.put("/profiles/fixture/automation-switches", json={
            "expected_version": current["version"],
            "switches": {**current["switches"], **overrides},
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        return saved.json()

    def _row(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def _pending(self):
        with self.store.engine.connect() as connection:
            return {row["id"] for row in _pending_operations(connection)}

    def _execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        }):
            return worker_tasks.execute_operation(operation_id)

    def test_resume_extraction_switch_off_defers_queue_until_resume(self):
        operation_id = enqueue_operation(self.store, "RESUME_EXTRACT_QUEUED", "resume-1", {
            "profile_id": "fixture",
            "resume_id": "resume-1",
            "resume_sha256": "a" * 64,
            "request_id": "queue-pause-extract-1",
            "extractor_version": 1,
        })
        profile_version = self.store.profile("fixture")["version"]
        self._set_switches(document_generation_enabled=False)
        self.assertEqual(self.store.profile("fixture")["version"], profile_version)

        self.assertNotIn(operation_id, self._pending())
        self.assertIsNone(claim(self.store, operation_id))
        with patch(
            "workers.tasks.extract_for_operation",
            side_effect=AssertionError("paused extraction reached parser"),
        ) as extract:
            paused = self._execute(operation_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], DOC_GEN_OFF)
        extract.assert_not_called()
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", None, 0),
        )

        reopened = Store(self.url)
        try:
            profile = reopened.profile("fixture")
            self.assertIs(
                profile["preferences"]["automation_switches"][
                    "document_generation_enabled"
                ],
                False,
            )
            with reopened.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertNotIn(operation_id, pending)
        finally:
            reopened.engine.dispose()

        self._set_switches(document_generation_enabled=True)
        self.assertIn(operation_id, self._pending())
        persisted = {}

        def persist(connection, operation, result):
            persisted["result"] = result

        with patch(
            "workers.tasks.extract_for_operation",
            return_value={"synthetic": "extraction"},
        ) as extract, patch("workers.tasks.persist_result", side_effect=persist):
            completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        extract.assert_called_once()
        self.assertEqual(persisted["result"], {"synthetic": "extraction"})
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("COMPLETED", None, 1),
        )
        with patch(
            "workers.tasks.extract_for_operation",
            side_effect=AssertionError("completed extraction must not rerun"),
        ):
            replay = self._execute(operation_id)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")

    def test_uploaded_comparison_switch_off_after_claim_requeues_without_running(self):
        operation_id = enqueue_operation(
            self.store, "UPLOADED_RESUME_COMPARE_QUEUED", "application-1", {
                "profile_id": "fixture",
                "application_id": "application-1",
                "base_revision_id": "b" * 32,
                "tailored_document_id": "c" * 32,
                "request_id": "queue-pause-compare-1",
                "queued_at": "2026-12-24T12:00:00+00:00",
            },
        )
        original_claim = worker_tasks.claim
        paused_once = {"done": False}

        def claim_then_pause(store, requested_id, **kwargs):
            claimed = original_claim(store, requested_id, **kwargs)
            if claimed is not None and not paused_once["done"]:
                paused_once["done"] = True
                self._set_switches(document_generation_enabled=False)
            return claimed

        with patch("workers.tasks.claim", side_effect=claim_then_pause), patch(
            "workers.tasks.compare_for_operation",
            side_effect=AssertionError("paused comparison ran"),
        ) as compare:
            paused = self._execute(operation_id)
        self.assertTrue(paused_once["done"])
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], DOC_GEN_OFF)
        compare.assert_not_called()
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", DOC_GEN_OFF, 1),
        )
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})

        self._set_switches(document_generation_enabled=True)
        with patch(
            "workers.tasks.compare_for_operation",
            return_value={"synthetic": "comparison"},
        ) as compare, patch("workers.tasks.complete_result", return_value=True):
            completed = self._execute(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        compare.assert_called_once()
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("COMPLETED", None, 2),
        )
        with patch(
            "workers.tasks.compare_for_operation",
            side_effect=AssertionError("completed comparison must not rerun"),
        ):
            replay = self._execute(operation_id)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")

    def test_document_worker_pause_is_isolated_to_the_selected_profile(self):
        other_id = "other-profile"
        self.store.save_profile({
            **PROFILE,
            "id": other_id,
            "name": "Synthetic Other Profile",
            "email": "other-profile@example.test",
        })
        paused = enqueue_operation(self.store, "RESUME_EXTRACT_QUEUED", "resume-a", {
            "profile_id": "fixture",
            "resume_id": "resume-a",
        })
        active = enqueue_operation(self.store, "RESUME_EXTRACT_QUEUED", "resume-b", {
            "profile_id": other_id,
            "resume_id": "resume-b",
        })
        self._set_switches(document_generation_enabled=False)

        pending = self._pending()
        self.assertNotIn(paused, pending)
        self.assertIn(active, pending)
        self.assertIsNone(claim(self.store, paused))
        claimed = claim(self.store, active)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], active)


class QueuePauseCompanyKindsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MonitoringFixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.store
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:8090", self.fixture.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)

    def _set_switch(self, enabled):
        current = self.client.get("/profiles/fixture/automation-switches")
        self.assertEqual(current.status_code, 200, current.text)
        current = current.json()
        saved = self.client.put("/profiles/fixture/automation-switches", json={
            "expected_version": current["version"],
            "switches": {
                **current["switches"], "company_discovery_enabled": enabled,
            },
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        return saved.json()

    def _row(self, operation_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one())

    def _pending(self):
        with self.store.engine.connect() as connection:
            return {row["id"] for row in _pending_operations(connection)}

    def _scheduled_refresh(self):
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 1, scheduled)
        return scheduled[0]["operation_id"]

    def _execute_with_fetch(self, operation_id):
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", self.fixture.fetch,
        ):
            return worker_tasks.execute_operation(operation_id)

    def test_company_source_refresh_switch_off_defers_until_resumed(self):
        self.fixture.configure()
        operation_id = self._scheduled_refresh()
        profile_version = self.store.profile("fixture")["version"]
        self._set_switch(False)
        self.assertEqual(self.store.profile("fixture")["version"], profile_version)

        self.assertNotIn(operation_id, self._pending())
        self.assertIsNone(claim(self.store, operation_id))
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("paused refresh reached network"),
        ):
            paused = worker_tasks.execute_operation(operation_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], COMPANY_OFF)
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", None, 0),
        )
        self.assertEqual(self.store.count("source_quality_observations"), 0)

        reopened = Store(self.store.url)
        try:
            profile = reopened.profile("fixture")
            self.assertIs(
                profile["preferences"]["automation_switches"][
                    "company_discovery_enabled"
                ],
                False,
            )
            with reopened.engine.connect() as connection:
                pending = {row["id"] for row in _pending_operations(connection)}
            self.assertNotIn(operation_id, pending)
        finally:
            reopened.engine.dispose()

        self._set_switch(True)
        self.assertIn(operation_id, self._pending())
        completed = self._execute_with_fetch(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("COMPLETED", None, 1),
        )
        self.assertEqual(self.store.count("source_quality_observations"), 1)
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("completed refresh must not repeat"),
        ):
            replay = worker_tasks.execute_operation(operation_id)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(self.store.count("source_quality_observations"), 1)

    def test_company_source_refresh_switch_off_after_claim_requeues(self):
        self.fixture.configure()
        operation_id = self._scheduled_refresh()
        original_claim = worker_tasks.claim
        paused_once = {"done": False}

        def claim_then_pause(store, requested_id, **kwargs):
            claimed = original_claim(store, requested_id, **kwargs)
            if claimed is not None and not paused_once["done"]:
                paused_once["done"] = True
                self._set_switch(False)
            return claimed

        with patch.dict(os.environ, self.fixture.env), patch(
            "workers.tasks.claim", side_effect=claim_then_pause,
        ), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("paused refresh reached network"),
        ):
            paused = worker_tasks.execute_operation(operation_id)
        self.assertTrue(paused_once["done"])
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], COMPANY_OFF)
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", COMPANY_OFF, 1),
        )
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertEqual(self.store.count("source_quality_observations"), 0)

        self._set_switch(True)
        completed = self._execute_with_fetch(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("COMPLETED", None, 2),
        )
        self.assertEqual(self.store.count("source_quality_observations"), 1)

    def test_company_discover_switch_off_defers_until_resumed(self):
        operation_id = enqueue_operation(self.store, "COMPANY_DISCOVER", "company-1", {
            "candidate": {
                "company_name": "Synthetic Employer",
                "company_website": "https://employer.example/",
            },
            "fetch_mode": "PUBLIC_HTTPS",
            "profile_id": "fixture",
            "trigger_reason": "USER_ADDED_COMPANY",
        })
        self._set_switch(False)

        self.assertNotIn(operation_id, self._pending())
        self.assertIsNone(claim(self.store, operation_id))
        with patch.dict(os.environ, self.fixture.env), patch(
            "workers.tasks.discover_company_source",
            side_effect=AssertionError("paused company discovery ran"),
        ) as discover:
            paused = worker_tasks.execute_operation(operation_id)
        self.assertEqual(paused["status"], "PAUSED", paused)
        self.assertEqual(paused["error"], COMPANY_OFF)
        discover.assert_not_called()
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", None, 0),
        )

        self._set_switch(True)
        self.assertIn(operation_id, self._pending())

        class SyntheticClient:
            def __init__(self, *args, **kwargs):
                pass

            def close(self):
                pass

        with patch.dict(os.environ, self.fixture.env), patch(
            "workers.tasks.PublicCompanyClient", SyntheticClient,
        ), patch(
            "workers.tasks.discover_company_source",
            return_value={"provider": "synthetic"},
        ) as discover:
            completed = worker_tasks.execute_operation(operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        discover.assert_called_once()
        row = self._row(operation_id)
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("COMPLETED", None, 1),
        )
        with patch.dict(os.environ, self.fixture.env), patch(
            "workers.tasks.discover_company_source",
            side_effect=AssertionError("completed discovery must not rerun"),
        ):
            replay = worker_tasks.execute_operation(operation_id)
        self.assertEqual(replay["status"], "ALREADY_CLAIMED_OR_CAPACITY")

    def test_company_profile_resolution_covers_lists_verifications_and_policy(self):
        other_id = "other-profile"
        self.store.save_profile(deepcopy(PROFILE) | {
            "id": other_id,
            "name": "Synthetic Other Profile",
            "email": "other-profile@example.test",
        })
        self._set_switch(False)
        with self.store.engine.connect() as connection:
            self.assertEqual(queue_pause_reason(
                self.store, connection, "COMPANY_SOURCE_REFRESH", "source-1",
                {"profile_ids": [other_id, "fixture"]},
            ), COMPANY_OFF)
            self.assertIsNone(queue_pause_reason(
                self.store, connection, "COMPANY_DISCOVER", "company-1",
                {"profile_id": other_id},
            ))
            self.assertEqual(queue_pause_reason(
                self.store, connection, "COMPANY_SOURCE_REFRESH", "source-1",
                {"profile_ids": [other_id], "verification": {"profile_id": "fixture"}},
            ), COMPANY_OFF)

        other = self.store.profile(other_id)
        other["preferences"]["company_discovery"]["company_discovery_enabled"] = False
        self.store.save_profile(other)
        with self.store.engine.connect() as connection:
            self.assertEqual(queue_pause_reason(
                self.store, connection, "COMPANY_DISCOVER", "company-1",
                {"profile_id": other_id},
            ), "COMPANY_DISCOVERY_DISABLED")


if __name__ == "__main__":
    unittest.main()
