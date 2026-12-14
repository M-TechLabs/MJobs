"""Synthetic saved-search campaign snapshot lineage checks for #459."""
from datetime import datetime, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.discovery.sources.collect import configure_source
from workers.tasks import execute_operation
from tests.integration.test_spine import PROFILE


class CampaignDiscoveryLineageTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-campaign-lineage-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'lineage.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.at = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
        self.source_id = configure_source(
            self.store, "campaign-lineage", provider="greenhouse", jitter_seconds=0,
        )
        self.save_search()

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def save_search(self, *, enabled=True, title="Systems Engineer",
                    allow_scheduled_discovery=True):
        return save_search_profile(self.store, {
            "id": "campaign-search",
            "profile_id": "fixture",
            "name": "Campaign search",
            "enabled": True,
            "include_titles": [title],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [self.source_id],
            "scheduler": {"enabled": enabled, "interval_seconds": 300},
            "campaign_configuration": {
                "automation_policy": {
                    "allow_scheduled_discovery": allow_scheduled_discovery,
                },
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                "limits": {"daily": 5},
            },
        })

    def operation_params(self, operation_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == operation_id,
            )).scalar_one()

    def run_malformed_snapshot_refusal(self, field, raw_value):
        scheduled = schedule_due_search_profiles(self.store, self.at)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        params = self.operation_params(operation_id)
        params["campaign_snapshot"][field] = raw_value
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(params=params))
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with patch.dict("os.environ", environment), \
                patch("workers.tasks.revalidate_browser_discovery_admission") as browser, \
                patch("workers.tasks.record_running_operation_progress") as progress, \
                patch("workers.tasks.collect_source") as collect:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        browser.assert_not_called()
        progress.assert_not_called()
        collect.assert_not_called()
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
            audit_rows = [dict(row) for row in connection.execute(
                select(m.audit).order_by(m.audit.c.id),
            ).mappings()]
        self.assertEqual(operation["state"], "BLOCKED")
        self.assertEqual(operation["error"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        history_rows = [row for row in audit_rows
                        if isinstance(row["action"], str)
                        and row["action"].startswith("SEARCH_RUN_")]
        self.assertEqual(history_rows, [])
        terminal_rows = [row for row in audit_rows
                         if row["entity_id"] == operation_id
                         and row["action"] == "OPERATION_ATTEMPT_FINISHED"]
        self.assertEqual(len(terminal_rows), 1)
        terminal_payload = terminal_rows[0]["payload"]
        self.assertEqual(terminal_payload["state"], "BLOCKED")
        self.assertEqual(terminal_payload["error"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        self.assertEqual(set(terminal_payload), {
            "state", "error", "attempt_count", "error_category",
        })
        serialized_audits = json.dumps([row["payload"] for row in audit_rows], sort_keys=True)
        self.assertNotIn(raw_value, serialized_audits)
        self.assertNotIn("campaign_snapshot", serialized_audits)

    def test_scheduler_queues_five_field_snapshot_and_duplicate_tick_is_idempotent(self):
        scheduled = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(scheduled["scheduled"]), 1)
        params = self.operation_params(scheduled["scheduled"][0]["operation_id"])
        saved = get_search_profile(self.store, "campaign-search")
        self.assertEqual(set(params["campaign_snapshot"]), {
            "id", "name", "criteria", "source_ids", "updated_at",
        })
        self.assertEqual(params["campaign_snapshot"], {
            key: saved[key] for key in ("id", "name", "criteria", "source_ids", "updated_at")
        })

        # A completed operation no longer blocks the source; the same tick is
        # still suppressed by the durable cadence receipt and idempotent key.
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == scheduled["scheduled"][0]["operation_id"],
            ).values(state="COMPLETED"))
        duplicate = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(duplicate["scheduled"], [])
        with self.store.engine.connect() as connection:
            count = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER",
            )).all()
        self.assertEqual(len(count), 1)

    def test_pause_then_resume_admits_a_campaign_without_duplicate_tick(self):
        self.save_search(enabled=False)
        paused = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(paused["scheduled"], [])

        self.save_search(enabled=True)
        resumed = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(resumed["scheduled"]), 1)
        repeated = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(repeated["scheduled"], [])

    def test_campaign_policy_false_suppresses_enqueue_and_collection(self):
        self.save_search(allow_scheduled_discovery=False)
        with patch("workers.tasks.collect_source") as collect:
            result = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(result["scheduled"], [])
        self.assertTrue(any(
            row["reason"] == "CAMPAIGN_AUTOMATION_DISABLED"
            for row in result["skipped"]
        ))
        with self.store.engine.connect() as connection:
            operations = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER",
            )).all()
        self.assertEqual(operations, [])
        collect.assert_not_called()

    def test_edit_after_enqueue_blocks_before_browser_progress_or_collection(self):
        scheduled = schedule_due_search_profiles(self.store, self.at)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        queued_snapshot = self.operation_params(operation_id)["campaign_snapshot"]
        self.save_search(title="Changed after enqueue")
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with patch.dict("os.environ", environment), \
                patch("workers.tasks.revalidate_browser_discovery_admission") as browser, \
                patch("workers.tasks.record_running_operation_progress") as progress, \
                patch("workers.tasks.collect_source") as collect:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        browser.assert_not_called()
        progress.assert_not_called()
        collect.assert_not_called()
        with self.store.engine.connect() as connection:
            history_rows = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "SEARCH_RUN_FAILED",
            )).mappings()]
        self.assertEqual(len(history_rows), 1)
        history_snapshot = history_rows[0]["payload"]["campaign_snapshot"]
        self.assertEqual(history_snapshot["id"], queued_snapshot["id"])
        self.assertEqual(
            history_snapshot["criteria"]["campaign_configuration"]["configuration_version"],
            queued_snapshot["criteria"]["campaign_configuration"]["configuration_version"],
        )

    def test_malformed_configured_snapshot_blocks_before_egress(self):
        self.run_malformed_snapshot_refusal("source_ids", "not-an-array")

    def test_malformed_campaign_updated_at_blocks_before_egress(self):
        self.run_malformed_snapshot_refusal("updated_at", "not-a-timestamp")

    def test_snapshot_is_rechecked_after_progress_immediately_before_provider_access(self):
        scheduled = schedule_due_search_profiles(self.store, self.at)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }

        def edit_after_initial_admission(*_args, **_kwargs):
            self.save_search(title="Edited before provider access")
            return True

        with patch.dict("os.environ", environment), \
                patch("workers.tasks.revalidate_browser_discovery_admission"), \
                patch("workers.tasks.record_running_operation_progress",
                      side_effect=edit_after_initial_admission) as progress, \
                patch("workers.tasks.collect_source") as collect:
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        progress.assert_called_once()
        collect.assert_not_called()

    def test_matching_snapshot_reaches_only_mocked_collection(self):
        scheduled = schedule_due_search_profiles(self.store, self.at)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with patch.dict("os.environ", environment), \
                patch("workers.tasks.revalidate_browser_discovery_admission"), \
                patch("workers.tasks.record_running_operation_progress", return_value=True), \
                patch("workers.tasks.collect_source", return_value={
                    "jobs_seen": 0, "duplicates": 0, "posting_activity": {},
                    "collection_result": None,
                }) as collect, \
                patch("workers.tasks._record_supported_collection_candidates"), \
                patch("workers.tasks._saved_search_candidate_job_ids", return_value=()), \
                patch("workers.tasks.recalculate"):
            result = execute_operation(operation_id)

        self.assertEqual(result["status"], "COMPLETED")
        collect.assert_called_once()

    def test_unversioned_legacy_saved_search_work_remains_valid(self):
        self.save_search(allow_scheduled_discovery=False)
        with self.store.engine.begin() as connection:
            row = connection.execute(select(m.search_profiles.c.criteria).where(
                m.search_profiles.c.id == "campaign-search",
            )).scalar_one()
            criteria = dict(row)
            criteria.pop("campaign_configuration")
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "campaign-search",
            ).values(criteria=criteria))
        scheduled = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(scheduled["scheduled"]), 1)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        self.assertNotIn("campaign_snapshot", self.operation_params(operation_id))
        # The lineage gate intentionally permits old unversioned queue input;
        # validation is local and cannot cause provider traffic.
        from workers.tasks import _load_saved_search_for_discovery
        loaded = _load_saved_search_for_discovery(
            self.store, self.source_id, "fixture", "campaign-search",
        )
        self.assertEqual(loaded["id"], "campaign-search")


if __name__ == "__main__":
    unittest.main()
