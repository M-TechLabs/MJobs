"""Synthetic saved-search campaign snapshot lineage checks for #459."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from unittest.mock import patch

from sqlalchemy import select, update
from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE
from workers.operations import recover_expired
from workers.tasks import execute_operation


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

    def crash_after_campaign_collection(self):
        scheduled_at = datetime.now(timezone.utc)
        self.source_id = configure_source(
            self.store, "default", provider="remotive", poll_interval=300, jitter_seconds=0,
        )
        self.save_search(title="Engineer")
        denied = schedule_due_search_profiles(self.store, scheduled_at, global_limits={"daily": 0})
        self.assertEqual(denied["scheduled"], [])
        self.assertIn({
            "source_id": self.source_id, "search_profile_id": "campaign-search",
            "reason": "GLOBAL_DAILY_LIMIT_REACHED",
        }, denied["skipped"])
        admitted = schedule_due_search_profiles(self.store, scheduled_at, global_limits={"daily": 1})
        scheduled, = admitted["scheduled"]
        operation_id = scheduled["operation_id"]
        queued = self.operation_params(operation_id)
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
            "MJOBS_REDIS_URL": "redis://127.0.0.1:1/0",
        }
        script = """
import os
import sys
from unittest.mock import patch

import httpx

from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD
from workers.tasks import execute_operation


def respond(request):
    assert request.method == "GET"
    assert request.url.host == "remotive.com"
    assert request.url.path == "/api/remote-jobs"
    return httpx.Response(200, json=RAW_REMOTIVE_PAYLOAD)


with patch("services.discovery.sources.http_client.SourceTransport",
           return_value=httpx.MockTransport(respond)), patch(
               "workers.tasks._record_supported_collection_candidates",
               side_effect=lambda *args: os._exit(73)):
    raise AssertionError(execute_operation(sys.argv[1]))
"""
        crashed = subprocess.run(
            [sys.executable, "-c", script, operation_id], env={**os.environ, **environment},
            capture_output=True, text=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(crashed.returncode, 73, crashed.stderr)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self.store.count(m.postings.name), 2)
        collection, = self.audit_payloads(self.source_id, "SOURCE_COLLECTION_COMPLETE")
        self.assertEqual(collection["jobs_seen"], 2)
        with self.store.engine.begin() as connection:
            running = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
            self.assertEqual((running["state"], running["attempt_count"]), ("RUNNING", 1))
            connection.execute(update(m.operations).where(
                m.operations.c.id == operation_id,
            ).values(lease_expires_at=scheduled_at.isoformat()))
        self.assertEqual(recover_expired(self.store), 1)
        self.assertEqual(recover_expired(self.store), 0)
        return operation_id, queued, environment

    def audit_payloads(self, entity_id, action):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == entity_id, m.audit.c.action == action,
            )).scalars().all()

    def test_crash_replay_obeys_global_pause_and_keeps_one_campaign_run(self):
        operation_id, queued, environment = self.crash_after_campaign_collection()
        route = "/profiles/fixture/automation-switches"
        app = create_app(self.store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE")
        with TestClient(app) as client, patch.dict(os.environ, environment), patch(
            "services.discovery.sources.http_client.SourceTransport",
            side_effect=AssertionError("Replay must use the committed collection"),
        ) as transport:
            current = client.get(route).json()
            paused = client.put(route, json={
                "expected_version": current["version"],
                "switches": {**current["switches"], "discovery_enabled": False},
            })
            self.assertEqual(paused.status_code, 200, paused.text)
            deferred = execute_operation(operation_id)
            self.assertEqual(deferred["status"], "PAUSED", deferred)
            self.assertEqual(deferred["error"], "AUTOMATION_DISCOVERY_DISABLED")
            self.assertEqual(self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED"), [])
            resumed = client.put(route, json={
                "expected_version": paused.json()["version"], "switches": current["switches"],
            })
            self.assertEqual(resumed.status_code, 200, resumed.text)
            self.assertEqual(self.store.profile("fixture")["version"], queued["profile_version"])

            result = execute_operation(operation_id)
            self.assertEqual(result["status"], "COMPLETED", result)
            self.assertEqual(execute_operation(operation_id)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
            transport.assert_not_called()

        run, = self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED")
        self.assertEqual(run["run_id"], f"{operation_id}:2")
        with self.store.engine.connect() as connection:
            request_id, = connection.execute(select(
                m.selected_search_match_snapshots.c.request_id,
            )).scalars().all()
        self.assertEqual(request_id, identity("campaign-match-run", run["run_id"]))
        self.assertEqual(run["results"], 2)
        self.assertEqual(run["duplicates"], 0)
        self.assertEqual(run["campaign_snapshot"], queued["campaign_snapshot"])
        self.assertEqual(run["profile_version"], queued["profile_version"])
        follow_up = schedule_due_search_profiles(
            self.store, datetime.now(timezone.utc) + timedelta(minutes=15),
            global_limits={"daily": 1},
        )
        self.assertEqual(follow_up["scheduled"], [])
        self.assertIn({
            "source_id": self.source_id, "search_profile_id": "campaign-search",
            "reason": "GLOBAL_DAILY_LIMIT_REACHED",
        }, follow_up["skipped"])
        self.assertEqual(len(self.audit_payloads(self.source_id, "SOURCE_COLLECTION_COMPLETE")), 1)
        self.assertEqual(len(self.audit_payloads("campaign-search", "SEARCH_PROFILE_SCHEDULE_ENQUEUED")), 1)
        self.assertEqual(self.store.count(m.postings.name), 2)
        self.assertEqual(self.store.count("applications"), 0)

    def test_crash_replay_refuses_changed_campaign_policy(self):
        operation_id, queued, environment = self.crash_after_campaign_collection()
        self.save_search(title="Engineer", allow_scheduled_discovery=False)
        with patch.dict(os.environ, environment), patch(
            "services.discovery.sources.http_client.SourceTransport",
            side_effect=AssertionError("Stale campaign may not collect"),
        ) as transport:
            result = execute_operation(operation_id)
            self.assertEqual(result["status"], "BLOCKED", result)
            self.assertEqual(result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
            transport.assert_not_called()
        failed, = self.audit_payloads("fixture", "SEARCH_RUN_FAILED")
        self.assertEqual(failed["run_id"], f"{operation_id}:2")
        self.assertEqual(failed["campaign_snapshot"], queued["campaign_snapshot"])
        self.assertEqual(failed["profile_version"], queued["profile_version"])
        self.assertEqual(self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED"), [])
        self.assertEqual(len(self.audit_payloads(self.source_id, "SOURCE_COLLECTION_COMPLETE")), 1)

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
        self.assertEqual(
            params["profile_version"],
            self.store.profile("fixture")["version"],
        )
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

    def test_disabling_campaign_after_enqueue_blocks_exact_profile_after_restart(self):
        scheduled = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(scheduled["scheduled"]), 1)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        queued_params = self.operation_params(operation_id)
        self.assertEqual(queued_params["profile_ids"], ["fixture"])
        self.assertEqual(queued_params["search_profile_id"], "campaign-search")
        self.assertTrue(
            queued_params["campaign_snapshot"]["criteria"]["campaign_configuration"]
            ["automation_policy"]["allow_scheduled_discovery"]
        )
        selected_profile_before = self.store.profile("fixture")
        unrelated_profile = deepcopy(PROFILE)
        unrelated_profile.update({"id": "fixture-unrelated", "name": "Jordan Fixture"})
        unrelated_profile["email"] = "jordan@example.test"
        self.store.save_profile(unrelated_profile)
        unrelated_profile_before = self.store.profile("fixture-unrelated")
        # Persist only this saved campaign's switch. Global automation switches
        # from spec section 152 are separate and are not part of this proof.
        self.save_search(allow_scheduled_discovery=False)
        disabled_campaign_before = get_search_profile(self.store, "campaign-search")
        self.assertEqual(self.store.profile("fixture"), selected_profile_before)
        self.store.engine.dispose()
        self.store = Store(self.store.url)
        self.assertEqual(self.operation_params(operation_id), queued_params)
        self.assertEqual(get_search_profile(self.store, "campaign-search")["criteria"]["campaign_configuration"]["automation_policy"]["allow_scheduled_discovery"], False)
        self.assertEqual(self.store.profile("fixture-unrelated"), unrelated_profile_before)
        self.assertEqual(self.store.profile("fixture"), selected_profile_before)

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
            self.assertEqual(operation["entity_id"], "fixture")
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(operation["error"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
            operation_count = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER",
                m.operations.c.params["search_profile_id"].as_string() == "campaign-search",
            )).all()
        self.assertEqual(len(operation_count), 1)
        self.assertEqual(get_search_profile(self.store, "campaign-search"), disabled_campaign_before)
        self.assertEqual(self.store.profile("fixture-unrelated"), unrelated_profile_before)
        self.assertEqual(self.store.profile("fixture"), selected_profile_before)

        follow_up = schedule_due_search_profiles(self.store, self.at + timedelta(seconds=600))
        self.assertEqual(follow_up["scheduled"], [])
        self.assertTrue(any(
            row["search_profile_id"] == "campaign-search"
            and row["reason"] == "CAMPAIGN_AUTOMATION_DISABLED"
            for row in follow_up["skipped"]
        ))
        with self.store.engine.connect() as connection:
            operation_count_after = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER",
                m.operations.c.params["search_profile_id"].as_string() == "campaign-search",
            )).all()
        self.assertEqual(operation_count_after, operation_count)
        self.assertEqual(self.store.profile("fixture-unrelated"), unrelated_profile_before)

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
        pinned_profile_version = self.store.profile("fixture")["version"]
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
        with self.store.engine.connect() as connection:
            completed = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "SEARCH_RUN_COMPLETED",
            )).scalars().all()
        completed_run, = [row for row in completed
                          if row.get("run_id", "").startswith(operation_id + ":")]
        self.assertEqual(completed_run["profile_version"], pinned_profile_version)
        self.assertEqual(completed_run["campaign_id"], "campaign-search")

    def run_checkpointed_campaign(self, *, replace_version=False, after_score=None):
        import httpx
        from services.discovery.matching import recalculate
        from tests.integration.test_remotive import RAW_REMOTIVE_PAYLOAD

        self.source_id = configure_source(self.store, "default", provider="remotive", jitter_seconds=0)
        self.save_search(title="Engineer")
        scheduled, = schedule_due_search_profiles(self.store, self.at)["scheduled"]
        operation_id = scheduled["operation_id"]
        queued = self.operation_params(operation_id)
        environment = {
            "MJOBS_DATABASE_URL": self.store.url, "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root), "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:1",
        }

        def respond(request):
            self.assertEqual((request.method, request.url.host, request.url.path),
                             ("GET", "remotive.com", "/api/remote-jobs"))
            return httpx.Response(200, json=RAW_REMOTIVE_PAYLOAD)

        def score(*args, **kwargs):
            self.assertEqual(kwargs["profile_version"], queued["profile_version"])
            self.assertEqual(kwargs["scoring_criteria"], queued["campaign_snapshot"]["criteria"])
            recalculate(*args, **kwargs)
            params = self.operation_params(operation_id)
            self.assertIn("resume_collection_checkpoint", params)
            if after_score is not None:
                after_score(operation_id, kwargs["candidate_job_ids"])
            if replace_version:
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                                       .values(params={**params, "profile_version": "0" * 64}))

        with patch.dict(os.environ, environment), patch(
            "services.discovery.sources.http_client.SourceTransport", return_value=httpx.MockTransport(respond),
        ), patch("workers.tasks.recalculate", side_effect=score) as scorer:
            result = execute_operation(operation_id)
            scorer.assert_called_once()
            self.assertTrue(scorer.call_args.kwargs["candidate_job_ids"])
            self.assertEqual(execute_operation(operation_id)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
        self.assertEqual(len(self.audit_payloads(self.source_id, "SOURCE_COLLECTION_COMPLETE")), 1)
        if result["status"] != "OWNERSHIP_EXPIRED":
            self.assertNotIn("resume_collection_checkpoint", self.operation_params(operation_id))
        return operation_id, queued, result

    def test_campaign_capture_uses_evaluated_rows_not_later_shared_scores(self):
        from services.discovery.matching import _evaluation_time
        from services.matching.saved_search_results import (
            capture_context, job_input_sha256, read_latest_captured_results,
        )

        with self.store.engine.begin() as connection:
            for direction in ("INCREASE", "DECREASE"):
                self.store._audit(connection, "fixture", "MATCH_PREFERENCE_APPLIED", {
                    "dimension": "salary", "direction": direction,
                })
        expected = []

        def overwrite_shared_scores(operation_id, job_ids):
            with self.store.engine.begin() as connection:
                for job_id in job_ids:
                    job = connection.execute(select(m.jobs).where(m.jobs.c.id == job_id)).mappings().one()
                    match = connection.execute(select(m.matches).where(
                        m.matches.c.job_id == job_id, m.matches.c.profile_id == "fixture",
                    )).mappings().one()
                    expected.append({"job_id": job_id, "job_input_sha256": job_input_sha256(job),
                                     **{key: match[key] for key in ("score", "components", "missing")}})
                connection.execute(update(m.matches).values(score=13, components={}, missing=[]))
                self.assertIsNone(connection.scalar(select(m.selected_search_match_snapshots.c.id)))

        instants = []

        def read_clock(connection):
            instant = _evaluation_time(connection)
            instants.append(datetime.fromisoformat(instant).isoformat())
            return instant

        with patch("services.discovery.matching._evaluation_time", side_effect=read_clock) as clock:
            operation_id, _, result = self.run_checkpointed_campaign(after_score=overwrite_shared_scores)
        clock.assert_called_once()
        self.assertEqual(result["status"], "COMPLETED", result)
        run, = self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED")
        receipt = read_latest_captured_results(self.store, "fixture", "campaign-search")
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["request_id"], identity("campaign-match-run", run["run_id"]))
        self.assertEqual(receipt["context"], capture_context(self.store, "fixture", "campaign-search"))
        self.assertEqual([receipt["evaluated_at"]], instants)
        self.assertEqual(receipt["results"], expected)
        self.assertEqual(receipt["sequence"], 1)
        self.assertEqual(run["run_id"], f"{operation_id}:1")
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 1)

    def test_campaign_capture_rejects_stale_job_without_partial_batch(self):
        def edit_job(operation_id, job_ids):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job_ids[-1])
                                   .values(description="Changed after scoring"))

        _, _, result = self.run_checkpointed_campaign(after_score=edit_job)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)
        self.assertEqual(self.store.count(m.selected_search_match_results.name), 0)

    def test_campaign_capture_rejects_changed_feedback(self):
        def edit_feedback(operation_id, job_ids):
            with self.store.engine.begin() as connection:
                self.store._audit(connection, "fixture", "MATCH_PREFERENCE_APPLIED", {
                    "job_id": job_ids[0], "dimension": "salary", "direction": "INCREASE",
                })

        _, _, result = self.run_checkpointed_campaign(after_score=edit_feedback)
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)

    def test_campaign_capture_never_acknowledges_a_newer_attempt(self):
        def replace_owner(operation_id, job_ids):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(m.operations.c.id == operation_id)
                                   .values(attempt_count=2))

        operation_id, _, result = self.run_checkpointed_campaign(after_score=replace_owner)
        self.assertEqual(result["status"], "OWNERSHIP_EXPIRED", result)
        self.assertIn("resume_collection_checkpoint", self.operation_params(operation_id))
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)
        self.assertEqual(self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED"), [])
        self.assertEqual(self.audit_payloads(operation_id, "OPERATION_ATTEMPT_FINISHED"), [])

    def test_campaign_capture_has_no_fallback_for_missing_evaluation_time(self):
        with patch("services.discovery.matching._evaluation_time", return_value=None):
            _, _, result = self.run_checkpointed_campaign()
        self.assertEqual(result["status"], "COMPLETED", result)
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)

    def test_campaign_capture_rolls_back_with_terminal_history(self):
        def reject_history(store, run, *, connection):
            self.assertEqual(connection.scalar(select(m.selected_search_match_snapshots.c.request_id)),
                             identity("campaign-match-run", run["run_id"]))
            self.assertIsNotNone(connection.scalar(select(m.selected_search_match_results.c.id)))
            raise RuntimeError("synthetic terminal history failure")

        with patch("workers.tasks.record_search_history", side_effect=reject_history), \
                self.assertRaisesRegex(RuntimeError, "synthetic terminal history failure"):
            self.run_checkpointed_campaign()
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)
        self.assertEqual(self.store.count(m.selected_search_match_results.name), 0)
        self.assertEqual(self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED"), [])
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.kind == "DISCOVER",
            )).mappings().one()
        self.assertEqual(operation["state"], "RUNNING")
        self.assertIn("resume_collection_checkpoint", operation["params"])
        self.assertEqual(self.audit_payloads(operation["id"], "OPERATION_ATTEMPT_FINISHED"), [])

    def test_finalization_accepts_own_checkpoint_and_records_one_pinned_attempt(self):
        operation_id, queued, result = self.run_checkpointed_campaign()
        self.assertEqual(result["status"], "COMPLETED", result)
        run, = self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED")
        self.assertEqual(run["run_id"], f"{operation_id}:1")
        self.assertEqual(run["results"], 2)
        self.assertEqual(run["profile_version"], queued["profile_version"])
        self.assertEqual(run["campaign_snapshot"], queued["campaign_snapshot"])

    def test_finalization_refuses_changed_campaign_inputs_under_the_same_attempt(self):
        operation_id, _, result = self.run_checkpointed_campaign(replace_version=True)
        self.assertEqual(result["status"], "BLOCKED", result)
        self.assertEqual(result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        self.assertEqual(self.audit_payloads("fixture", "SEARCH_RUN_COMPLETED"), [])
        self.assertEqual(self.audit_payloads("fixture", "SEARCH_RUN_FAILED"), [])
        terminal, = self.audit_payloads(operation_id, "OPERATION_ATTEMPT_FINISHED")
        self.assertEqual((terminal["state"], terminal["attempt_count"]), ("BLOCKED", 1))
        self.assertEqual(self.store.count(m.selected_search_match_snapshots.name), 0)

    def test_profile_edit_after_enqueue_blocks_before_egress_and_retains_pinned_lineage(self):
        initial_version = self.store.profile("fixture")["version"]
        scheduled = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(len(scheduled["scheduled"]), 1)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        queued_params = self.operation_params(operation_id)
        self.assertEqual(queued_params["profile_version"], initial_version)
        self.assertEqual(
            self.store.profile("fixture", initial_version)["version"],
            initial_version,
        )

        self.store.save_profile({**PROFILE, "name": "Edited synthetic profile"})
        edited_version = self.store.profile("fixture")["version"]
        self.assertNotEqual(edited_version, initial_version)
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
        self.assertEqual(self.operation_params(operation_id)["profile_version"], initial_version)
        with self.store.engine.connect() as connection:
            failed = [row["payload"] for row in connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "SEARCH_RUN_FAILED",
            )).mappings()]
        failed_run, = [row for row in failed
                       if row.get("run_id", "").startswith(operation_id + ":")]
        self.assertEqual(failed_run["profile_version"], initial_version)
        self.assertEqual(failed_run["campaign_snapshot"], queued_params["campaign_snapshot"])

    def test_missing_malformed_or_stale_profile_snapshot_blocks_before_egress(self):
        from services.discovery.search_profiles import FixtureSearchUnavailable
        from workers.tasks import _load_saved_search_for_discovery

        scheduled = schedule_due_search_profiles(self.store, self.at)
        operation_id = scheduled["scheduled"][0]["operation_id"]
        params = self.operation_params(operation_id)
        snapshot = params["campaign_snapshot"]
        valid_version = params["profile_version"]
        for version in (None, "", "not-a-profile-version", "0" * 64):
            with self.subTest(version=version):
                with self.assertRaises(FixtureSearchUnavailable) as caught:
                    _load_saved_search_for_discovery(
                        self.store, self.source_id, "fixture", "campaign-search",
                        campaign_snapshot=snapshot, profile_version=version,
                    )
                self.assertEqual(caught.exception.code, "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
        loaded = _load_saved_search_for_discovery(
            self.store, self.source_id, "fixture", "campaign-search",
            campaign_snapshot=snapshot, profile_version=valid_version,
        )
        self.assertEqual(loaded["id"], "campaign-search")

    def test_missing_profile_snapshot_row_skips_campaign_without_enqueueing(self):
        self.store.save_profile({**PROFILE, "name": "Second synthetic profile version"})
        current_version = self.store.profile("fixture")["version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.profile_versions.delete().where(
                m.profile_versions.c.profile_id == "fixture",
                m.profile_versions.c.version == current_version,
            ))
        result = schedule_due_search_profiles(self.store, self.at)
        self.assertEqual(result["scheduled"], [])
        self.assertIn(
            ("campaign-search", "CAMPAIGN_PROFILE_SNAPSHOT_UNAVAILABLE"),
            {(row["search_profile_id"], row["reason"]) for row in result["skipped"]},
        )
        with self.store.engine.connect() as connection:
            operations = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER",
            )).all()
        self.assertEqual(operations, [])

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

    def test_manual_legacy_snapshot_uses_current_search_after_edit(self):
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
        saved = get_search_profile(self.store, "campaign-search")
        app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            accepted = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "legacy-manual-collect-success",
                "search_profile_id": "campaign-search",
            })
            self.assertEqual(accepted.status_code, 202, accepted.text)
            operation_id = accepted.json()["operation_id"]
            snapshot = self.operation_params(operation_id)["campaign_snapshot"]
            self.assertEqual(set(snapshot), {
                "id", "name", "criteria", "source_ids", "updated_at",
            })
            self.assertEqual(snapshot, {
                key: saved[key] for key in ("id", "name", "criteria", "source_ids", "updated_at")
            })
            self.assertNotIn("campaign_configuration", snapshot["criteria"])

            edited = client.put("/search-profiles", json={
                "id": "campaign-search", "profile_id": "fixture",
                "name": "Current legacy campaign",
                "include_titles": ["Data Engineer"], "remote": "EXCLUDED",
                "source_ids": [self.source_id],
            })
            self.assertEqual(edited.status_code, 200, edited.text)
            current_search = get_search_profile(self.store, "campaign-search")
            self.assertEqual(current_search["name"], "Current legacy campaign")
            self.assertEqual(current_search["profile_id"], "fixture")
            self.assertTrue(current_search["enabled"])
            self.assertEqual(current_search["source_ids"], [self.source_id])
            self.assertEqual(current_search["criteria"]["include_titles"], ["Data Engineer"])
            self.assertEqual(current_search["criteria"]["remote"], "EXCLUDED")
            self.assertNotIn("campaign_configuration", current_search["criteria"])

            environment = {
                "MJOBS_DATABASE_URL": self.store.url,
                "MJOBS_OPERATION_MODE": "FIXTURE",
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
            }
            observed_searches = []

            def capture_current_search(_store, source_id, search_profile):
                observed_searches.append((source_id, search_profile))
                return ()

            with patch.dict("os.environ", environment), \
                    patch("workers.tasks.revalidate_browser_discovery_admission"), \
                    patch("workers.tasks.record_running_operation_progress", return_value=True), \
                    patch("workers.tasks.collect_source", return_value={
                        "jobs_seen": 0, "duplicates": 0, "posting_activity": {},
                        "collection_result": None,
                    }) as collect, \
                    patch("workers.tasks._record_supported_collection_candidates"), \
                    patch("workers.tasks._saved_search_candidate_job_ids",
                          side_effect=capture_current_search), \
                    patch("workers.tasks.recalculate") as recalculate:
                completed = execute_operation(operation_id)
            self.assertEqual(completed["status"], "COMPLETED")
            collect.assert_called_once()
            self.assertEqual(collect.call_args.args[1:3], (self.source_id, "fixture"))
            self.assertEqual(len(observed_searches), 1)
            admitted_source, admitted_search = observed_searches[0]
            self.assertEqual(admitted_source, self.source_id)
            self.assertEqual(admitted_search["profile_id"], "fixture")
            self.assertTrue(admitted_search["enabled"])
            self.assertEqual(admitted_search["source_ids"], [self.source_id])
            self.assertEqual(admitted_search["criteria"]["include_titles"], ["Data Engineer"])
            self.assertEqual(admitted_search["criteria"]["remote"], "EXCLUDED")
            recalculate.assert_called_once()
            self.assertEqual(
                recalculate.call_args.kwargs["scoring_criteria"]["include_titles"],
                ["Data Engineer"],
            )
            self.assertEqual(
                recalculate.call_args.kwargs["scoring_criteria"]["remote"], "EXCLUDED",
            )
            with self.store.engine.connect() as connection:
                completed_rows = [row["payload"] for row in connection.execute(select(m.audit.c.payload).where(
                    m.audit.c.entity_id == "fixture",
                    m.audit.c.action == "SEARCH_RUN_COMPLETED",
                )).mappings()]
            completed_payload, = [row for row in completed_rows
                                  if row.get("run_id", "").startswith(operation_id + ":")]
            self.assertEqual(completed_payload["filters"]["include_titles"], ["Data Engineer"])
            self.assertEqual(completed_payload["filters"]["remote"], "EXCLUDED")
            self.assertEqual(completed_payload["campaign_snapshot"], snapshot)

            failed_accepted = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "legacy-manual-collect-failure",
                "search_profile_id": "campaign-search",
            })
            self.assertEqual(failed_accepted.status_code, 202, failed_accepted.text)
            failed_operation_id = failed_accepted.json()["operation_id"]
            failed_snapshot = self.operation_params(failed_operation_id)["campaign_snapshot"]
            with patch.dict("os.environ", environment), \
                    patch("workers.tasks.revalidate_browser_discovery_admission"), \
                    patch("workers.tasks.record_running_operation_progress", return_value=True), \
                    patch("workers.tasks.collect_source", side_effect=RuntimeError("synthetic failure")) as collect:
                failed = execute_operation(failed_operation_id)
            self.assertEqual(failed["status"], "DEAD_LETTERED")
            self.assertEqual(failed["error_category"], "RuntimeError")
            collect.assert_called_once()

        with self.store.engine.connect() as connection:
            failed_operation = connection.execute(select(m.operations).where(
                m.operations.c.id == failed_operation_id,
            )).mappings().one()
            terminal_rows = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == failed_operation_id,
                m.audit.c.action == "OPERATION_DEAD_LETTERED",
            )).mappings()]
            failed_rows = [dict(row) for row in connection.execute(select(m.audit).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action == "SEARCH_RUN_FAILED",
            )).mappings()]
        self.assertEqual(failed_operation["state"], "DEAD_LETTERED")
        self.assertEqual(failed_operation["error"], "RuntimeError")
        terminal, = terminal_rows
        self.assertEqual(terminal["payload"]["state"], "DEAD_LETTERED")
        self.assertEqual(terminal["payload"]["error"], "RuntimeError")
        self.assertEqual(terminal["payload"]["attempt_count"], failed_operation["attempt_count"])
        self.assertIsNone(terminal["payload"]["error_category"])
        failure_payload, = [row["payload"] for row in failed_rows
                             if row["payload"].get("run_id", "").startswith(
                                 failed_operation_id + ":")]
        self.assertEqual(failure_payload["status"], "FAILED")
        self.assertEqual(failure_payload["errors"], ["RuntimeError"])
        self.assertEqual(failure_payload["search_profile_id"], "campaign-search")
        self.assertEqual(failure_payload["campaign_id"], "campaign-search")
        self.assertEqual(failure_payload["campaign_snapshot"], failed_snapshot)

    def test_configured_legacy_snapshot_mismatches_block_before_collection(self):
        self.save_search(allow_scheduled_discovery=False)
        legacy = get_search_profile(self.store, "campaign-search")
        with self.store.engine.begin() as connection:
            criteria = dict(legacy["criteria"])
            criteria.pop("campaign_configuration")
            connection.execute(update(m.search_profiles).where(
                m.search_profiles.c.id == "campaign-search",
            ).values(criteria=criteria))
        app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with TestClient(app) as client:
            legacy_accepted = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "legacy-configured-mismatch",
                "search_profile_id": "campaign-search",
            })
            self.assertEqual(legacy_accepted.status_code, 202, legacy_accepted.text)
            legacy_operation_id = legacy_accepted.json()["operation_id"]
            legacy_snapshot = self.operation_params(legacy_operation_id)["campaign_snapshot"]
            self.save_search()
            with patch.dict("os.environ", environment), \
                    patch("workers.tasks.revalidate_browser_discovery_admission") as browser, \
                    patch("workers.tasks.record_running_operation_progress") as progress, \
                    patch("workers.tasks.collect_source") as collect:
                legacy_result = execute_operation(legacy_operation_id)
            self.assertEqual(legacy_result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
            browser.assert_not_called()
            progress.assert_not_called()
            collect.assert_not_called()

            configured_accepted = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "configured-legacy-mismatch",
                "search_profile_id": "campaign-search",
            })
            self.assertEqual(configured_accepted.status_code, 202, configured_accepted.text)
            configured_operation_id = configured_accepted.json()["operation_id"]
            configured_snapshot = self.operation_params(configured_operation_id)["campaign_snapshot"]
            with self.store.engine.begin() as connection:
                current = connection.execute(select(m.search_profiles.c.criteria).where(
                    m.search_profiles.c.id == "campaign-search",
                )).scalar_one()
                criteria = dict(current)
                criteria.pop("campaign_configuration")
                connection.execute(update(m.search_profiles).where(
                    m.search_profiles.c.id == "campaign-search",
                ).values(criteria=criteria))
            with patch.dict("os.environ", environment), \
                    patch("workers.tasks.revalidate_browser_discovery_admission") as browser, \
                    patch("workers.tasks.record_running_operation_progress") as progress, \
                    patch("workers.tasks.collect_source") as collect:
                configured_result = execute_operation(configured_operation_id)
            self.assertEqual(configured_result["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID")
            browser.assert_not_called()
            progress.assert_not_called()
            collect.assert_not_called()

        self.assertNotIn("campaign_configuration", legacy_snapshot["criteria"])
        self.assertIn("campaign_configuration", configured_snapshot["criteria"])
        with self.store.engine.connect() as connection:
            mismatch_history = [row["payload"] for row in connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == "fixture",
                m.audit.c.action.in_(("SEARCH_RUN_FAILED", "SEARCH_RUN_COMPLETED")),
            )).mappings()]
        for operation_id in (legacy_operation_id, configured_operation_id):
            self.assertFalse(any(
                isinstance(row.get("run_id"), str)
                and row["run_id"].startswith(operation_id + ":")
                for row in mismatch_history
            ))


if __name__ == "__main__":
    unittest.main()
