"""MJ-REQ-153/#152 mid-run switch transitions on the fail-closed execution gate."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.monitoring import schedule_company_sources
from services.company_discovery.public_client import PublicCompanyClient
from tests.integration.test_company_monitoring_recovery import MonitoringFixture
from tests.integration.test_spine import PROFILE
from workers import tasks as worker_tasks
from workers.dispatch import enqueue_operation


DOC_GEN_OFF = "AUTOMATION_DOCUMENT_GENERATION_DISABLED"
COMPANY_OFF = "AUTOMATION_COMPANY_DISCOVERY_DISABLED"


def set_switch(store, name, value, profile_id="fixture"):
    profile = store.profile(profile_id)
    profile["preferences"].setdefault("automation_switches", {})[name] = value
    store.save_profile(profile)


def operation_row(store, operation_id):
    with store.engine.connect() as connection:
        return dict(connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one())


class DocumentQueueMidRunSwitchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mid-run-doc-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'doc.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(PROFILE))

    def _execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        }):
            return worker_tasks.execute_operation(operation_id)

    def _extraction_operation(self, request_id, resume_id):
        return enqueue_operation(self.store, "RESUME_EXTRACT_QUEUED", resume_id, {
            "profile_id": "fixture",
            "resume_id": resume_id,
            "resume_sha256": "a" * 64,
            "request_id": request_id,
            "extractor_version": 1,
        })

    def _comparison_operation(self, request_id):
        return enqueue_operation(
            self.store, "UPLOADED_RESUME_COMPARE_QUEUED", "application-mid-run", {
                "profile_id": "fixture",
                "application_id": "application-mid-run",
                "base_revision_id": "base-revision",
                "base_version": 1,
                "upload_id": "upload-mid-run",
                "upload_sha256": "b" * 64,
                "tailored_document_id": "tailored-document",
                "target_version": 1,
                "target_sha256": "c" * 64,
                "target_profile_version": "d" * 64,
                "comparator_version": 1,
                "request_id": request_id,
                "queued_at": "2026-12-24T00:00:00+00:00",
            },
        )

    def test_resume_extraction_switch_off_mid_run_requeues_and_resumes_once(self):
        operation_id = self._extraction_operation(
            "mid-run-extract-1", "resume-mid-run-1",
        )
        calls = []
        persisted = {}

        def extract_then_pause(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                set_switch(self.store, "document_generation_enabled", False)
            return {"synthetic": "extraction"}

        with patch(
            "workers.tasks.extract_for_operation", side_effect=extract_then_pause,
        ), patch(
            "workers.tasks.persist_result",
            side_effect=lambda connection, operation, result: persisted.update(result=result),
        ):
            result = self._execute(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("result", persisted)
        row = operation_row(self.store, operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})

        set_switch(self.store, "document_generation_enabled", True)
        with patch(
            "workers.tasks.extract_for_operation", side_effect=extract_then_pause,
        ), patch(
            "workers.tasks.persist_result",
            side_effect=lambda connection, operation, result: persisted.update(result=result),
        ):
            resumed = self._execute(operation_id)
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertEqual(len(calls), 2)
        self.assertEqual(persisted["result"], {"synthetic": "extraction"})
        row = operation_row(self.store, operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))

        set_switch(self.store, "document_generation_enabled", False)
        queued_later = self._extraction_operation(
            "mid-run-extract-2", "resume-mid-run-2",
        )
        with patch(
            "workers.tasks.extract_for_operation",
            side_effect=AssertionError("switch-OFF extraction must not run"),
        ) as extract:
            blocked = self._execute(queued_later)
        self.assertEqual(blocked["status"], "PAUSED", blocked)
        self.assertEqual(blocked["error"], DOC_GEN_OFF)
        extract.assert_not_called()
        row = operation_row(self.store, queued_later)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", None))

    def test_uploaded_comparison_switch_off_mid_run_requeues_and_resumes_once(self):
        operation_id = self._comparison_operation("mid-run-compare-1")
        calls = []

        def compare_then_pause(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                set_switch(self.store, "document_generation_enabled", False)
            return {"synthetic": "comparison"}

        with patch(
            "workers.tasks.compare_for_operation", side_effect=compare_then_pause,
        ) as compare, patch("workers.tasks.complete_result", return_value=True):
            result = self._execute(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        compare.assert_called_once()
        row = operation_row(self.store, operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 1))

        set_switch(self.store, "document_generation_enabled", True)
        with patch(
            "workers.tasks.compare_for_operation", side_effect=compare_then_pause,
        ) as resumed_compare, patch("workers.tasks.complete_result", return_value=True):
            resumed = self._execute(operation_id)
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertEqual(len(calls), 2)
        resumed_compare.assert_called_once()
        row = operation_row(self.store, operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("COMPLETED", 2))

        set_switch(self.store, "document_generation_enabled", False)
        queued_later = self._comparison_operation("mid-run-compare-2")
        with patch(
            "workers.tasks.compare_for_operation",
            side_effect=AssertionError("switch-OFF comparison must not run"),
        ) as compare_later, patch(
            "workers.tasks.complete_result", return_value=True,
        ):
            blocked = self._execute(queued_later)
        self.assertEqual(blocked["status"], "PAUSED", blocked)
        self.assertEqual(blocked["error"], DOC_GEN_OFF)
        compare_later.assert_not_called()
        row = operation_row(self.store, queued_later)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", None))


class CompanyQueueMidRunSwitchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MonitoringFixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.store

    def _row(self, operation_id):
        return operation_row(self.store, operation_id)

    def _scheduled_refresh(self):
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 1, scheduled)
        return scheduled[0]["operation_id"]

    def test_company_refresh_switch_off_mid_run_requeues_and_resumes(self):
        self.fixture.configure()
        operation_id = self._scheduled_refresh()
        switched = {"done": False}

        def fetch_then_switch(url, deadline):
            response = self.fixture.fetch(url, deadline)
            if not switched["done"]:
                switched["done"] = True
                set_switch(self.store, "company_discovery_enabled", False)
            return response

        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=fetch_then_switch,
        ) as fetch:
            result = worker_tasks.execute_operation(operation_id)

        self.assertTrue(switched["done"])
        self.assertTrue(fetch.called)
        self.assertEqual(result["status"], "PAUSED", result)
        monitor = self.fixture.monitor()
        self.assertNotEqual(monitor["completed_operation_id"], operation_id)
        with self.store.engine.connect() as connection:
            failed = list(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == self.fixture.source["id"],
                m.audit.c.action == "COMPANY_SOURCE_REFRESH_FAILED",
            )).scalars())
        self.assertEqual(len(failed), 1)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", COMPANY_OFF))

        set_switch(self.store, "company_discovery_enabled", True)
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self.fixture.fetch,
        ) as resumed_fetch:
            resumed = worker_tasks.execute_operation(operation_id)
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertTrue(resumed_fetch.called)
        self.assertEqual(self.fixture.monitor()["status"], "HEALTHY")

    def test_automatic_monitored_source_discovery_is_attributed_and_resumes(self):
        self.fixture.configure()
        self.fixture.pages["/careers"] = (
            '<link rel="alternate" type="application/feed+json" href="/jobs-v2.json">'
        )
        refresh_id = self._scheduled_refresh()
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", self.fixture.fetch,
        ):
            refresh = worker_tasks.execute_operation(refresh_id)
        self.assertEqual(refresh["status"], "BLOCKED", refresh)
        monitor = self.fixture.monitor()
        self.assertEqual(monitor["status"], "REDISCOVERY_REQUIRED")
        operation_id = monitor["rediscovery_operation_id"]
        self.assertIsNotNone(operation_id)
        operation = self._row(operation_id)
        self.assertEqual(operation["kind"], "COMPANY_DISCOVER")
        self.assertIsNone(operation["params"].get("profile_id"))
        self.assertEqual(operation["params"].get("profile_ids"), ["fixture"])

        set_switch(self.store, "company_discovery_enabled", False)
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once",
            side_effect=AssertionError("automatic rediscovery must not fetch"),
        ) as fetch:
            blocked = worker_tasks.execute_operation(operation_id)
        self.assertEqual(blocked["status"], "PAUSED", blocked)
        self.assertEqual(blocked["error"], COMPANY_OFF)
        fetch.assert_not_called()
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", None))

        set_switch(self.store, "company_discovery_enabled", True)
        self.fixture.pages["/careers"] = (
            '<link rel="alternate" type="application/feed+json" href="/jobs.json">'
        )
        with patch.dict(os.environ, self.fixture.env), patch.object(
            PublicCompanyClient, "_request_once", side_effect=self.fixture.fetch,
        ) as resumed_fetch:
            resumed = worker_tasks.execute_operation(operation_id)
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        self.assertTrue(resumed_fetch.called)
        row = self._row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("COMPLETED", None))


class UnboundAiPrepareTerminalBlockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-unbound-queue-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.url = f"sqlite:///{(self.root / 'unbound.db').as_posix()}"
        self.store = Store(self.url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(dict(PROFILE))

    def _execute(self, operation_id):
        with patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url,
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        }):
            return worker_tasks.execute_operation(operation_id)

    def test_unbound_ai_evaluation_and_prepare_are_terminal_blocked(self):
        cases = (
            (
                "AI_EVALUATE_QUEUED", "",
                {"request_id": "unbound-ai-evaluation"},
                "AUTOMATION_AI_PROCESSING_DISABLED",
            ),
            (
                "PREPARE", "",
                {"job_id": "unbound-preparation"},
                "AUTOMATION_APPLICATION_PREP_DISABLED",
            ),
        )
        for kind, entity_id, params, code in cases:
            with self.subTest(kind=kind):
                operation_id = enqueue_operation(
                    self.store, kind, entity_id, params,
                )
                result = self._execute(operation_id)
                self.assertEqual(result["status"], "BLOCKED", result)
                self.assertEqual(result["error_category"], code)
                row = operation_row(self.store, operation_id)
                self.assertEqual(
                    (row["state"], row["error"], row["attempt_count"]),
                    ("BLOCKED", code, 1),
                )
                self.assertEqual(row["recovery_metadata"], {"action": "MANUAL_REVIEW"})
                self.assertIsNotNone(row["completed_at"])
                with self.store.engine.connect() as connection:
                    paused_audits = list(connection.execute(select(m.audit.c.id).where(
                        m.audit.c.entity_id == operation_id,
                        m.audit.c.action == "OPERATION_PAUSED_BY_SWITCH",
                    )).scalars())
                self.assertEqual(paused_audits, [])

                replay = self._execute(operation_id)
                self.assertEqual(
                    replay["status"], "ALREADY_CLAIMED_OR_CAPACITY", replay,
                )
                row = operation_row(self.store, operation_id)
                self.assertEqual((row["state"], row["attempt_count"]), ("BLOCKED", 1))


if __name__ == "__main__":
    unittest.main()
