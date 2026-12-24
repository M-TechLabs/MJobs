"""MJ-REQ-153 worker-side deferral: paused discovery stays queued, unclaimed, and resumable."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from workers.dispatch import enqueue_operation
from workers.tasks import _paused_discovery_operation, execute_operation


AT = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


class DiscoveryPauseDeferral154Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-discovery-pause-", ignore_cleanup_errors=True)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'pause.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.store.save_profile(PROFILE)
        self.source_id = configure_source(self.store, "pause-source", poll_interval=300, jitter_seconds=0)
        save_search_profile(self.store, {
            "id": "pause-search", "profile_id": "fixture", "name": "pause-search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.source_id],
        })
        self.operation_id = enqueue_operation(self.store, "DISCOVER", "fixture", {
            "profile_ids": ["fixture"], "search_profile_id": "pause-search",
            "source_id": self.source_id, "scheduled_for": AT.isoformat(),
        })

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def set_switches(self, **overrides):
        switches = {
            "discovery_enabled": True, "company_discovery_enabled": True,
            "ai_processing_enabled": False, "document_generation_enabled": True,
            "application_prep_enabled": True, "auto_submit_enabled": False,
            **overrides,
        }
        self.store.save_profile({**PROFILE, "preferences": {"automation_switches": switches}})

    def operation_state(self):
        with self.store.engine.connect() as connection:
            return tuple(connection.execute(select(
                m.operations.c.state, m.operations.c.attempt_count,
            ).where(m.operations.c.id == self.operation_id)).one())

    def execute(self):
        database_url = f"sqlite:///{(self.root / 'pause.db').as_posix()}"
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch("workers.tasks.claim", side_effect=AssertionError("paused op was claimed")):
            return execute_operation(self.operation_id)

    def resume(self):
        database_url = f"sqlite:///{(self.root / 'pause.db').as_posix()}"
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": "PERSONAL",
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch("workers.tasks.collect_source") as collect, patch("workers.tasks.recalculate"):
            result = execute_operation(self.operation_id)
        return result, collect

    def test_discovery_switch_off_defers_queued_work_until_resumed(self):
        self.set_switches(discovery_enabled=False)

        self.assertEqual(_paused_discovery_operation(self.store, self.operation_id),
                         "AUTOMATION_DISCOVERY_DISABLED")
        result = self.execute()
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "AUTOMATION_DISCOVERY_DISABLED")
        self.assertEqual(self.operation_state(), ("QUEUED", 0))

        self.set_switches(discovery_enabled=True)
        self.assertIsNone(_paused_discovery_operation(self.store, self.operation_id))
        self.assertEqual(self.operation_state(), ("QUEUED", 0))

    def test_disabled_saved_search_defers_queued_work_until_resumed(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "pause-search").values(enabled=False))

        self.assertEqual(_paused_discovery_operation(self.store, self.operation_id),
                         "SAVED_SEARCH_PAUSED")
        result = self.execute()
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "SAVED_SEARCH_PAUSED")
        self.assertEqual(self.operation_state(), ("QUEUED", 0))

        with self.store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "pause-search").values(enabled=True))
        self.assertIsNone(_paused_discovery_operation(self.store, self.operation_id))
        resumed, collect = self.resume()
        self.assertEqual(resumed["status"], "COMPLETED", resumed)
        collect.assert_called_once()
        self.assertEqual(self.operation_state(), ("COMPLETED", 1))

    def test_disabled_source_defers_queued_discovery(self):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(enabled=False))

        self.assertEqual(_paused_discovery_operation(self.store, self.operation_id), "SOURCE_PAUSED")
        self.assertEqual(self.execute()["status"], "PAUSED")
        self.assertEqual(self.operation_state(), ("QUEUED", 0))

    def test_company_source_refresh_is_not_deferred_by_discovery_switch(self):
        self.set_switches(discovery_enabled=False)
        company_operation = enqueue_operation(
            self.store, "COMPANY_SOURCE_REFRESH", "company-source-fixture",
            {"source_id": "company-source-fixture", "profile_ids": ["fixture"]},
        )

        self.assertIsNone(_paused_discovery_operation(self.store, company_operation))


if __name__ == "__main__":
    unittest.main()
