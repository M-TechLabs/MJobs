"""MJ-REQ-153 review fixes: pause races, cancel and fencing, campaign resume, and paused lanes."""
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
from services.discovery.sources.errors import SourceError
from tests.integration.test_spine import PROFILE
from workers.dispatch import _pending_operations, enqueue_operation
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

    def pause_source(self, enabled):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(
                m.job_sources.c.id == self.source_id).values(enabled=enabled))

    def pause_search(self, enabled):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "race-search").values(enabled=enabled))

    def set_discovery_switch(self, enabled):
        self.store.save_profile({**PROFILE, "preferences": {"automation_switches": {
            "discovery_enabled": enabled, "company_discovery_enabled": True,
            "ai_processing_enabled": False, "document_generation_enabled": True,
            "application_prep_enabled": True, "auto_submit_enabled": False,
        }}})

    def row(self, operation_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(
                m.operations.c.state, m.operations.c.attempt_count, m.operations.c.error,
                m.operations.c.cancel_requested, m.operations.c.recovery_metadata,
            ).where(m.operations.c.id == operation_id)).mappings().one()

    def audits(self, operation_id, action):
        with self.store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == operation_id, m.audit.c.action == action)).mappings()]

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
        # The pre-claim check saw no pause; the source pause commits before the claim.
        with patch("workers.tasks._paused_discovery_operation", return_value=None):
            self.pause_source(False)
            result, collect = self.execute_once(operation_id)

        self.assertNotEqual(result.get("status"), "COMPLETED")
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))

    def test_pause_all_between_lane_selection_and_enqueue_stops_source_tick(self):
        from services.discovery import scheduler

        select_profiles = scheduler._source_profile_ids

        def pause_after_selection(source, profiles):
            selected = select_profiles(source, profiles)
            self.assertEqual(selected, ["fixture"])
            profile = self.store.profile("fixture")
            profile["preferences"]["automation_switches"]["paused"] = True
            self.store.save_profile(profile)
            return selected

        with patch.object(scheduler, "_source_profile_ids", side_effect=pause_after_selection):
            tick = schedule_due_sources(self.store, AT)
        self.assertEqual(tick["scheduled"], [])
        self.assertEqual(tick["skipped"][0]["reason"], "AUTOMATION_DISCOVERY_DISABLED")
        self.assertEqual(self.store.count(m.operations.name), 0)

    def test_pause_all_after_claim_defers_until_profile_resumes(self):
        operation_id = self.enqueue()

        def set_paused(paused):
            profile = self.store.profile("fixture")
            profile["preferences"]["automation_switches"]["paused"] = paused
            self.store.save_profile(profile)

        def pause_after_claim(store, requested_id, **kwargs):
            claimed = real_claim(store, requested_id, **kwargs)
            self.assertIsNotNone(claimed)
            set_paused(True)
            return claimed

        with patch("workers.tasks.claim", side_effect=pause_after_claim):
            result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "PAUSED", result)
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        self.assertIsNone(real_claim(self.store, operation_id))
        with self.store.engine.connect() as connection:
            self.assertNotIn(operation_id, {r["id"] for r in _pending_operations(connection)})
        set_paused(False)
        with self.store.engine.connect() as connection:
            self.assertIn(operation_id, {r["id"] for r in _pending_operations(connection)})
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        collect.assert_called_once()

    def test_pause_after_claim_requeues_before_any_search_work(self):
        operation_id = self.enqueue()

        def pause_after_claim(store, requested_id, **kwargs):
            claimed = real_claim(store, requested_id, **kwargs)
            self.pause_source(False)
            return claimed

        with patch("workers.tasks.claim", side_effect=pause_after_claim):
            result, collect = self.execute_once(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "SOURCE_PAUSED")
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 1))
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})

        self.pause_source(True)
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        collect.assert_called_once()
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_cancel_plus_pause_after_claim_terminates_instead_of_stranding_queue(self):
        operation_id = self.enqueue()

        def cancel_and_pause_after_claim(store, requested_id, **kwargs):
            claimed = real_claim(store, requested_id, **kwargs)
            self.pause_source(False)
            with store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == requested_id).values(cancel_requested=True))
            return claimed

        with patch("workers.tasks.claim", side_effect=cancel_and_pause_after_claim):
            result, collect = self.execute_once(operation_id)

        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual(row["state"], "CANCELLED", result)
        self.assertEqual(row["error"], "CANCEL_REQUESTED")
        self.assertEqual(result["status"], "CANCELLED")

    def test_attempt_fence_blocks_requeue_after_ownership_changed(self):
        operation_id = self.enqueue()

        def pause_and_takeover_after_claim(store, requested_id, **kwargs):
            claimed = real_claim(store, requested_id, **kwargs)
            self.pause_source(False)
            with store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == requested_id).values(
                        attempt_count=m.operations.c.attempt_count + 1))
            return claimed

        with patch("workers.tasks.claim", side_effect=pause_and_takeover_after_claim):
            result, collect = self.execute_once(operation_id)

        self.assertEqual(result["status"], "OWNERSHIP_EXPIRED", result)
        collect.assert_not_called()
        self.assertEqual(self.row(operation_id)["state"], "RUNNING")

    def test_source_paused_mid_run_requeues_and_audits_the_original_failure(self):
        operation_id = self.enqueue()

        def pause_then_fail(*args, **kwargs):
            self.pause_source(False)
            raise SourceError("SOURCE_DISABLED")

        result, collect = self.execute_once(operation_id, collect_side_effect=pause_then_fail)

        self.assertEqual(result["status"], "PAUSED", result)
        collect.assert_called_once()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", "SOURCE_PAUSED"))
        audit = self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["payload"]["original_error"], "SOURCE_DISABLED")

        self.pause_source(True)
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_other_failures_while_paused_are_not_requeued(self):
        operation_id = self.enqueue()

        def pause_then_break(*args, **kwargs):
            self.pause_source(False)
            raise ValueError("BOOM_NOT_PAUSE_CAUSED")

        result, collect = self.execute_once(operation_id, collect_side_effect=pause_then_break)

        self.assertNotEqual(result.get("status"), "PAUSED", result)
        self.assertNotEqual(self.row(operation_id)["state"], "QUEUED")
        self.assertEqual(self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE"), [])

    def test_paused_saved_search_requeues_after_claim_and_resumes_once(self):
        operation_id = self.enqueue()

        def pause_after_claim(store, requested_id, **kwargs):
            claimed = real_claim(store, requested_id, **kwargs)
            self.pause_search(False)
            return claimed

        with patch("workers.tasks.claim", side_effect=pause_after_claim):
            result, collect = self.execute_once(operation_id)

        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "SAVED_SEARCH_PAUSED")
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 1))
        self.assertEqual(row["error"], "SAVED_SEARCH_PAUSED")
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})

        self.pause_search(True)
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        collect.assert_called_once()
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_paused_saved_search_mid_run_requeues_and_audits_the_original_failure(self):
        operation_id = self.enqueue()

        def pause_then_check(*args, **kwargs):
            self.pause_search(False)
            kwargs["check"]()

        result, collect = self.execute_once(operation_id, collect_side_effect=pause_then_check)

        self.assertEqual(result["status"], "PAUSED", result)
        collect.assert_called_once()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["error"]), ("QUEUED", "SAVED_SEARCH_PAUSED"))
        self.assertEqual(row["attempt_count"], 1)
        self.assertEqual(row["recovery_metadata"], {"action": "RESUME"})
        audit = self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["payload"]["original_error"], "SAVED_SEARCH_PAUSED")
        self.assertEqual(audit[0]["payload"]["pause_reason"], "SAVED_SEARCH_PAUSED")

        self.pause_search(True)
        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        collect.assert_called_once()
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")
        self.assertEqual(len(self.audits(operation_id, "DISCOVER_PAUSED_AFTER_FAILURE")), 1)

    def test_paused_saved_search_queued_discovery_does_not_block_another_search(self):
        self.enqueue()
        save_search_profile(self.store, {
            "id": "other-search", "profile_id": "fixture", "name": "Other search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 600},
        })
        self.pause_search(False)

        result = schedule_due_sources(self.store, AT)

        scheduled = [row["search_profile_id"] for row in result["saved_searches"]["scheduled"]]
        self.assertIn("other-search", scheduled)

    def test_paused_profile_queued_discovery_does_not_block_another_profiles_search(self):
        second = "fixture-two"
        self.store.save_profile({**PROFILE, "id": second, "email": "second@example.test",
                                 "facts": [dict(f) for f in PROFILE["facts"]],
                                 "answers": [dict(a) for a in PROFILE.get("answers", [])]})
        save_search_profile(self.store, {
            "id": "other-search", "profile_id": second, "name": "Other search",
            "enabled": True, "include_titles": ["Engineer"], "remote": "ANY",
            "employment_types": [], "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 600},
        })
        self.enqueue()
        self.set_discovery_switch(False)

        with self.store.engine.connect() as connection:
            sources = [dict(r) for r in connection.execute(select(m.job_sources)).mappings()]
        projection = next(row for row in read_source_policy_schedule(
            self.store, sources, AT)["sources"] if row["source_id"] == self.source_id)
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
            for enabled in (False, True):
                edit = client.put("/search-profiles", json={
                    "id": "campaign-race", "profile_id": "fixture",
                    "name": "Synthetic roles", "enabled": enabled,
                })
                self.assertEqual(edit.status_code, 200, edit.text)

        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertNotIn(result.get("error"), ("DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",))
        collect.assert_called_once()
        self.assertEqual(self.row(operation_id)["state"], "COMPLETED")

    def test_paused_campaign_search_defers_then_resumes_through_partial_put(self):
        with TestClient(self.app) as client:
            queued = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "campaign-pause-defer",
                "search_profile_id": "campaign-race",
            })
            self.assertEqual(queued.status_code, 202, queued.text)
            operation_id = queued.json()["operation_id"]
            paused = client.put("/search-profiles", json={
                "id": "campaign-race", "profile_id": "fixture",
                "name": "Synthetic roles", "enabled": False,
            })
            self.assertEqual(paused.status_code, 200, paused.text)

        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "PAUSED", result)
        self.assertEqual(result["error"], "SAVED_SEARCH_PAUSED")
        collect.assert_not_called()
        row = self.row(operation_id)
        self.assertEqual((row["state"], row["attempt_count"]), ("QUEUED", 0))

        with TestClient(self.app) as client:
            resumed = client.put("/search-profiles", json={
                "id": "campaign-race", "profile_id": "fixture",
                "name": "Synthetic roles", "enabled": True,
            })
            self.assertEqual(resumed.status_code, 200, resumed.text)

        result, collect = self.execute_once(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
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
