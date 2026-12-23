"""MJ-REQ-153 review fixes: pause races, campaign partial-PUT resume, and paused queue lanes."""
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import read_source_policy_schedule, schedule_due_sources
from services.discovery.search_profiles import save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from workers import tasks
from workers.dispatch import enqueue_operation
from workers.operations import claim as real_claim
from workers.tasks import execute_operation


AT = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)


class DiscoveryPauseRaceBase(unittest.TestCase):
    mode = "PERSONAL"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(
            prefix="mjobs-discovery-race-", ignore_cleanup_errors=True)
        self.root = Path(self.directory.name)
        self.database = self.root / "race.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode(self.mode)
        self.store.save_profile(dict(PROFILE))
        self.source_id = configure_source(self.store, "race-board", poll_interval=300, jitter_seconds=0)
        save_search_profile(self.store, {
            "id": "race-search", "profile_id": "fixture", "name": "Race search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.source_id],
        })

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def enqueue(self):
        return enqueue_operation(self.store, "DISCOVER", "fixture", {
            "profile_ids": ["fixture"], "search_profile_id": "race-search",
            "source_id": self.source_id, "scheduled_for": AT.isoformat(),
        })

    def pause_search(self, enabled):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "race-search").values(enabled=enabled))

    def pause_source(self, enabled):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(enabled=enabled))

    def row(self, operation_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(
                m.operations.c.state, m.operations.c.attempt_count, m.operations.c.error,
                m.operations.c.recovery_metadata,
            ).where(m.operations.c.id == operation_id)).mappings().one()

    def execute_once(self, operation_id, collect_side_effect=None):
        database_url = f"sqlite:///{self.database.as_posix()}"
        with patch.dict("os.environ", {
            "MJOBS_OPERATION_MODE": self.mode,
            "MJOBS_DATABASE_URL": database_url,
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_OUTPUT_DIR": str(self.root),
        }), patch("workers.tasks.collect_source", side_effect=collect_side_effect) as collect, \
                patch("workers.tasks.recalculate"):
            result = execute_operation(operation_id)
        return result, collect


class DiscoveryPauseRaceTests(DiscoveryPauseRaceBase):
    def test_pause_before_claim_keeps_queued_operation_unclaimed(self):
        operation_id = self.enqueue()
        # The worker's pre-claim check saw no pause; the pause commits before the claim.
        with patch("workers.tasks._paused_discovery_operation", return_value=None):
            self.pause_search(False)
            result, collect = self.execute_once(operation_id)

        self.assertNotEqual(result.get("status"), "COMPLETED")
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))

    def test_pause_after_claim_requeues_before_any_search_work(self):
        operation_id = self.enqueue()

        def pause_after_claim(store, requested_id, **kwargs):
            claimed = real_claim(store, requested_id, **kwargs)
            self.pause_search(False)
            return claimed

        with patch("workers.tasks.claim", side_effect=pause_after_claim):
            result, collect = self.execute_once(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "SEARCH_PROFILE_PAUSED")
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})

        self.pause_search(True)
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        collect.assert_called_once()
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_source_disabled_mid_run_requeues_instead_of_dead_lettering(self):
        operation_id = self.enqueue()

        def disable_then_fail(*args, **kwargs):
            self.pause_source(False)
            raise ValueError("SOURCE_DISABLED")

        result, collect = self.execute_once(operation_id, collect_side_effect=disable_then_fail)

        self.assertEqual(result["status"], "PAUSED", result)
        collect.assert_called_once()
        row = self.row(operation_id)
        self.assertEqual(row["state"], "QUEUED")
        self.assertEqual(row["error"], "SOURCE_PAUSED")
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})

        self.pause_source(True)
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_real_failure_while_not_paused_still_dead_letters(self):
        operation_id = self.enqueue()
        result, collect = self.execute_once(operation_id, collect_side_effect=ValueError("BOOM_NOT_PAUSE"))

        self.assertNotEqual(result.get("status"), "PAUSED", result)
        self.assertNotEqual(self.row(operation_id)["state"], "QUEUED")

    def test_paused_queued_discovery_does_not_block_other_searches_on_its_source(self):
        save_search_profile(self.store, {
            "id": "other-search", "profile_id": "fixture", "name": "Other search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 600},
        })
        self.enqueue()
        self.pause_search(False)
        projection = next(row for row in read_source_policy_schedule(
            self.store, [dict(r) for r in self._sources()], AT)["sources"]
            if row["source_id"] == self.source_id)
        self.assertNotEqual(projection["state"], "ACTIVE_QUEUED", projection)

        result = schedule_due_sources(self.store, AT)

        scheduled = [row["search_profile_id"] for row in result["saved_searches"]["scheduled"]]
        self.assertIn("other-search", scheduled)

    def test_unpaused_queued_discovery_still_blocks_its_source(self):
        save_search_profile(self.store, {
            "id": "other-search", "profile_id": "fixture", "name": "Other search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 600},
        })
        self.enqueue()

        result = schedule_due_sources(self.store, AT)

        self.assertEqual(result["saved_searches"]["scheduled"], [])
        self.assertIn("ACTIVE_OPERATION", [row["reason"] for row in result["saved_searches"]["skipped"]])

    def _sources(self):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.job_sources)).mappings())


class CampaignPartialPutResumeTests(DiscoveryPauseRaceBase):
    mode = "FIXTURE"

    def setUp(self):
        super().setUp()
        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        save_search_profile(self.store, {
            "id": "campaign-race", "profile_id": "fixture", "name": "Synthetic roles",
            "include_titles": ["Systems Engineer"], "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 3600},
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "automation_policy": {"allow_scheduled_discovery": True},
                "limits": {"hourly": 5, "daily": 10, "company": 1},
            },
        })

    def test_pause_and_resume_partial_puts_keep_campaign_operation_runnable(self):
        with TestClient(self.app) as client:
            queued = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "campaign-pause-resume",
                "search_profile_id": "campaign-race",
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]
            paused = client.put("/search-profiles", json={
                "id": "campaign-race", "profile_id": "fixture",
                "name": "Synthetic roles", "enabled": False,
            })
            self.assertEqual(paused.status_code, 200, paused.text)
            refused, collect = self.execute_once(operation_id)
            self.assertEqual(refused["status"], "PAUSED", refused)
            collect.assert_not_called()

            resumed = client.put("/search-profiles", json={
                "id": "campaign-race", "profile_id": "fixture",
                "name": "Synthetic roles", "enabled": True,
            })
            self.assertEqual(resumed.status_code, 200, resumed.text)

        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertNotIn(result.get("error"), ("DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",))
        collect.assert_called_once()
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_criteria_change_still_invalidates_a_campaign_snapshot(self):
        with TestClient(self.app) as client:
            queued = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "campaign-criteria-change",
                "search_profile_id": "campaign-race",
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]
            edited = client.put("/search-profiles", json={
                "id": "campaign-race", "profile_id": "fixture",
                "name": "Synthetic roles", "include_titles": ["Platform Engineer"],
            })
            self.assertEqual(edited.status_code, 200, edited.text)

        result, collect = self.execute_once(operation_id)
        collect.assert_not_called()
        self.assertEqual(self.row(operation_id)["state"], "BLOCKED")
        self.assertEqual(self.row(operation_id)["error"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")


if __name__ == "__main__":
    unittest.main()
