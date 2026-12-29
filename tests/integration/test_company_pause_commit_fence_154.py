"""Late company pause must roll back company import transactions (MJ-REQ-153, Refs #154)."""
from __future__ import annotations

import os
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import func, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.company_discovery import fixture_monitoring as fixture_monitor
from services.company_discovery.endpoints import parse_public_job_feed
from services.company_discovery.public_client import PublicFetchError
from services.discovery import company_feed
from services.discovery.pause import (
    COMPANY_AUTOMATION_PAUSE_ACTION,
    COMPANY_PAUSED_CODE,
    company_pause_state,
    discovery_operation_company_ids,
    is_company_paused,
    pause_company,
    resume_company,
)
from services.discovery.pipeline import MockClient
from services.discovery.sources.collect import configure_source
from services.matching import user_match_feedback
from tests.integration.test_company_monitoring_recovery import MonitoringFixture
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim
from workers.tasks import execute_operation


class FixtureMonitoringCompanyPauseCommitFenceTests(unittest.TestCase):
    """A late pause inside the fixture refresh import transaction loses nothing."""

    def setUp(self):
        from tests.integration.test_fixture_company_monitoring import (
            FixtureCompanyMonitoringTests,
        )
        self.fixture = FixtureCompanyMonitoringTests(
            "test_direct_refresh_preserves_jobs_and_does_not_fetch_board_or_rediscover",
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.store = self.fixture.store
        self.origin = self.fixture.origin
        self.source = self.fixture.source
        self.company_id = self.source["company_id"]
        configured = self.fixture.configure()
        due = datetime.fromisoformat(configured["next_due"])
        scheduled = fixture_monitor.schedule_fixture_sources(
            self.store, self.origin, at=due,
        )["scheduled"]
        self.assertEqual(len(scheduled), 1)
        self.operation_id = scheduled[0]["operation_id"]

    def _env(self):
        return {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OUTPUT_DIR": str(Path(self.fixture.directory.name) / "out"),
        }

    def _count(self, table):
        with self.store.engine.connect() as connection:
            return int(connection.execute(
                select(func.count()).select_from(table),
            ).scalar_one())

    def _refresh_receipts(self):
        with self.store.engine.connect() as connection:
            return int(connection.execute(
                select(func.count()).select_from(m.audit).where(
                    m.audit.c.action == fixture_monitor.RECEIPT,
                    m.audit.c.payload["operation_id"].as_string() == self.operation_id,
                ),
            ).scalar_one())

    def _row(self, store=None):
        with (store or self.store).engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == self.operation_id,
            )).mappings().one())

    def test_late_company_pause_during_fixture_import_rolls_back_and_resumes_once(self):
        before_postings = self._count(m.postings)
        before_jobs = self._count(m.jobs)
        before_receipts = self._refresh_receipts()
        original = user_match_feedback.list_feedback_preferences_on
        paused = {"done": False}

        def pause_then_load(*args, **kwargs):
            result = original(*args, **kwargs)
            if not paused["done"]:
                paused["done"] = True
                pause_company(
                    self.store, self.company_id, reason="Late fixture pause",
                    expected_revision=0,
                )
            return result

        with patch.dict(os.environ, self._env()), patch.object(
            user_match_feedback, "list_feedback_preferences_on",
            side_effect=pause_then_load,
        ):
            result = execute_operation(self.operation_id)

        self.assertTrue(paused["done"])
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error_category"], COMPANY_PAUSED_CODE)
        row = self._row()
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", COMPANY_PAUSED_CODE, 1),
        )
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertIsNone(row["completed_at"])
        # The transaction rolled back jobs, postings, monitor receipt and status.
        self.assertEqual(self._count(m.postings), before_postings)
        self.assertEqual(self._count(m.jobs), before_jobs)
        self.assertEqual(self._refresh_receipts(), before_receipts)
        with self.store.engine.connect() as connection:
            self.assertFalse(fixture_monitor.fixture_refresh_saved(
                connection, row,
            ))
            self.assertTrue(is_company_paused(connection, self.company_id))
        monitor = fixture_monitor.read_fixture_monitoring(
            self.store, self.origin, "fixture", self.source["id"],
        )
        self.assertNotEqual(monitor["status"], "HEALTHY")
        self.assertIsNone(monitor["completed_operation_id"])

        # A fresh store still reads the durable pause and the queued operation.
        reopened = Store(self.store.url)
        try:
            with reopened.engine.connect() as connection:
                state = company_pause_state(connection, self.company_id)
                pending = {item["id"] for item in _pending_operations(connection)}
            self.assertEqual((state["paused"], state["revision"], state["reason"]),
                             (True, 1, "Late fixture pause"))
            self.assertNotIn(self.operation_id, pending)
        finally:
            reopened.engine.dispose()
        self.assertIsNone(claim(self.store, self.operation_id))
        with patch.dict(os.environ, self._env()):
            still_paused = execute_operation(self.operation_id)
        self.assertEqual(still_paused["status"], "PAUSED", still_paused)
        self.assertEqual(self._row()["attempt_count"], 1)

        resume_company(self.store, self.company_id, reason="Resume fixture", expected_revision=1)
        with self.store.engine.connect() as connection:
            self.assertIn(self.operation_id, {item["id"] for item in _pending_operations(connection)})
        with patch.dict(os.environ, self._env()):
            completed = execute_operation(self.operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        final = self._row()
        self.assertEqual(
            (final["state"], final["error"], final["attempt_count"]),
            ("COMPLETED", None, 2),
        )
        self.assertEqual(self._refresh_receipts(), before_receipts + 1)
        with self.store.engine.connect() as connection:
            self.assertTrue(fixture_monitor.fixture_refresh_saved(connection, final))
        monitor = fixture_monitor.read_fixture_monitoring(
            self.store, self.origin, "fixture", self.source["id"],
        )
        self.assertEqual(monitor["status"], "HEALTHY")
        self.assertEqual(monitor["completed_operation_id"], self.operation_id)

    def test_mid_run_source_pause_during_fixture_import_requeues_and_resumes_once(self):
        before_receipts = self._refresh_receipts()
        original_get = MockClient.get
        paused = {"done": False}

        def pause_after_fetch(client, url):
            response = original_get(client, url)
            if not paused["done"]:
                paused["done"] = True
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.company_sources).where(
                        m.company_sources.c.id == self.source["id"],
                    ).values(enabled=False))
            return response

        with patch.dict(os.environ, self._env()), patch.object(
            MockClient, "get", pause_after_fetch,
        ):
            result = execute_operation(self.operation_id)

        self.assertTrue(paused["done"], result)
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error_category"], "SOURCE_PAUSED")
        row = self._row()
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"], row["retry_count"]),
            ("QUEUED", "SOURCE_PAUSED", 1, 0),
        )
        self.assertIsNone(row["next_attempt_at"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertIsNone(row["completed_at"])
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertIsNone(claim(self.store, self.operation_id))
        with self.store.engine.connect() as connection:
            audit_rows = list(connection.execute(select(
                m.audit.c.action, m.audit.c.payload,
            ).where(
                m.audit.c.entity_id == self.operation_id,
            )).mappings())
            self.assertFalse(fixture_monitor.fixture_refresh_saved(connection, row))
        audits = {audit["action"]: audit["payload"] for audit in audit_rows}
        self.assertIn("COMPANY_DISCOVER_PAUSED", audits)
        self.assertEqual(audits["COMPANY_DISCOVER_PAUSED"]["original_error"], "SOURCE_PAUSED")
        self.assertEqual(audits["COMPANY_DISCOVER_PAUSED"]["pause_reason"], "SOURCE_PAUSED")
        self.assertNotIn("OPERATION_DEAD_LETTERED", audits)
        self.assertEqual(self._refresh_receipts(), before_receipts)

        with patch.dict(os.environ, self._env()):
            still_paused = execute_operation(self.operation_id)
        self.assertEqual(still_paused["status"], "PAUSED", still_paused)
        self.assertEqual(still_paused["error"], "SOURCE_PAUSED", still_paused)
        row = self._row()
        self.assertEqual(
            (row["state"], row["error"], row["attempt_count"]),
            ("QUEUED", "SOURCE_PAUSED", 1),
        )

        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_sources).where(
                m.company_sources.c.id == self.source["id"],
            ).values(enabled=True))
        with patch.dict(os.environ, self._env()):
            completed = execute_operation(self.operation_id)
        self.assertEqual(completed["status"], "COMPLETED", completed)
        final = self._row()
        self.assertEqual(
            (final["state"], final["error"], final["attempt_count"]),
            ("COMPLETED", None, 2),
        )
        self.assertEqual(final["id"], row["id"])
        self.assertEqual(final["params"], row["params"])
        self.assertEqual(self._refresh_receipts(), before_receipts + 1)
        with self.store.engine.connect() as connection:
            self.assertTrue(fixture_monitor.fixture_refresh_saved(connection, final))


class CompanyFeedCompanyPauseCommitFenceTests(unittest.TestCase):
    """The company feed import transaction checks pause again at its final fence."""

    def setUp(self):
        self.fixture = MonitoringFixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.store
        self.fixture.configure()
        self.items = parse_public_job_feed(
            self.fixture.pages["/jobs.json"], "PUBLIC_JSON",
        )

    def _count(self, table):
        with self.store.engine.connect() as connection:
            return int(connection.execute(
                select(func.count()).select_from(table),
            ).scalar_one())

    def test_late_company_pause_inside_feed_import_rolls_back_everything(self):
        profile = self.store.profile("fixture")
        before_postings = self._count(m.postings)
        before_observations = self._count(m.source_quality_observations)
        before_matches = self._count(m.matches)
        before_jobs = self._count(m.jobs)
        before_audits = self._count(m.audit)
        stamp = now()

        def pause_at_final_receipt(connection):
            connection.execute(m.audit.insert().values(
                id="late-company-pause-inside-import",
                entity_id=self.fixture.company,
                action=COMPANY_AUTOMATION_PAUSE_ACTION,
                payload={
                    "company_id": self.fixture.company,
                    "paused": True,
                    "previous_paused": False,
                    "revision": 1,
                    "reason": "Late feed import pause",
                    "updated_at": stamp,
                },
                timestamp=stamp,
            ))

        with self.assertRaises(PublicFetchError) as caught:
            company_feed.import_company_feed_jobs(
                self.store,
                company_id=self.fixture.company,
                source_id=self.fixture.source["id"],
                provider=self.fixture.source["provider"],
                tenant=self.fixture.source["tenant"],
                endpoint=self.fixture.source["endpoint"],
                strategy=self.fixture.source["collection_strategy"],
                items=self.items,
                profile_id="fixture",
                profile_version=profile["version"],
                check=lambda: None,
                fetch_available=True,
                import_receipt=pause_at_final_receipt,
            )
        self.assertEqual(caught.exception.code, COMPANY_PAUSED_CODE)
        self.assertEqual(self._count(m.postings), before_postings)
        self.assertEqual(self._count(m.source_quality_observations), before_observations)
        self.assertEqual(self._count(m.matches), before_matches)
        self.assertEqual(self._count(m.jobs), before_jobs)
        self.assertEqual(self._count(m.audit), before_audits)
        with self.store.engine.connect() as connection:
            self.assertFalse(is_company_paused(connection, self.fixture.company))
            self.assertIsNone(connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == "late-company-pause-inside-import",
            )).scalar_one_or_none())


class CompanyPauseDispatchScopeTests(unittest.TestCase):
    """Paused company source-refresh and source DISCOVER rows stay out of dispatch."""

    def setUp(self):
        self.fixture = MonitoringFixture()
        self.addCleanup(self.fixture.close)
        self.store = self.fixture.store
        self.fixture.configure()
        self.job_source_id = configure_source(
            self.store, "late-pause-board", poll_interval=300, jitter_seconds=0,
        )
        from services.company_discovery.monitoring import schedule_company_sources
        scheduled = schedule_company_sources(self.store)["scheduled"]
        self.assertEqual(len(scheduled), 1)
        refresh = scheduled[0]
        self.refresh_id = refresh["operation_id"]
        self.refresh_entity = self.fixture.source["id"]
        with self.store.engine.begin() as connection:
            connection.execute(m.company_sources.update().where(
                m.company_sources.c.id == self.fixture.source["id"],
            ).values(collector_source_id=self.job_source_id))
        with self.store.engine.connect() as connection:
            self.refresh_params = connection.execute(select(
                m.operations.c.params,
            ).where(m.operations.c.id == self.refresh_id)).scalar_one()
        self.discover_id = enqueue_operation(
            self.store, "DISCOVER", "fixture",
            {"source_id": self.job_source_id, "profile_ids": ["fixture"]},
        )

    def test_paused_company_discovery_rows_leave_dispatch_until_resume(self):
        with self.store.engine.connect() as connection:
            self.assertEqual(
                discovery_operation_company_ids(
                    connection, "DISCOVER", "fixture",
                    {"source_id": self.job_source_id, "profile_ids": ["fixture"]},
                ),
                {self.fixture.company},
            )
            self.assertEqual(
                discovery_operation_company_ids(
                    connection, "COMPANY_SOURCE_REFRESH",
                    self.refresh_entity, self.refresh_params,
                ),
                {self.fixture.company},
            )
        pause_company(self.store, self.fixture.company, reason="Late dispatch pause")
        with self.store.engine.connect() as connection:
            pending = {row["id"] for row in _pending_operations(connection)}
        self.assertNotIn(self.discover_id, pending)
        self.assertNotIn(self.refresh_id, pending)
        resume_company(self.store, self.fixture.company, reason="Resume dispatch")
        with self.store.engine.connect() as connection:
            pending = {row["id"] for row in _pending_operations(connection)}
        self.assertIn(self.discover_id, pending)
        self.assertIn(self.refresh_id, pending)


if __name__ == "__main__":
    unittest.main()
