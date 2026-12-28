"""Synthetic SQLite persistence checks for #459 campaign settings transfer."""
import os
import tempfile
import unittest
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.campaign_configuration import validate_campaign_configuration
from services.discovery.scheduler import schedule_due_search_profiles
from services.discovery.search_history import list_search_history
from services.discovery.search_profiles import get_search_profile, list_search_profiles
from services.discovery.sources.collect import configure_source
from services.settings_transfer import export_settings
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation

CAMPAIGN_ID = "campaign-transfer-459"
CAMPAIGN_NAME = "Campaign transfer 459"
CAMPAIGN_SETTINGS = {
    "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
    "automation_policy": {"allow_scheduled_discovery": True},
    "limits": {"hourly": 4, "daily": 7, "company": 2},
}


class CampaignSettingsTransferTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-campaign-settings-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.source = self.open_store("source")
        self.target = self.open_store("target")
        for store in (self.source, self.target):
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(deepcopy(PROFILE))
        self.source_id = configure_source(
            self.source, "campaign-transfer-source", poll_interval=300, jitter_seconds=0,
        )
        self.at = datetime(2026, 12, 27, 18, 0, tzinfo=UTC)

    def open_store(self, name):
        database_url = f"sqlite:///{(self.root / (name + '.db')).as_posix()}"
        store = Store(database_url)
        store.migrate()
        self.addCleanup(store.engine.dispose)
        return store

    def client(self, store):
        client = TestClient(create_app(
            store, "http://127.0.0.1:1", self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(client.close)
        return client

    def save_campaign(self):
        response = self.client(self.source).put("/search-profiles", json={
            "id": CAMPAIGN_ID,
            "profile_id": "fixture",
            "name": CAMPAIGN_NAME,
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 1800},
            "campaign_configuration": CAMPAIGN_SETTINGS,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return get_search_profile(self.source, CAMPAIGN_ID)

    def exported_campaign_payload(self):
        response = self.client(self.source).get("/profiles/fixture/settings/export")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_campaign_configuration_round_trips_through_settings_api_and_schedules(self):
        saved = self.save_campaign()
        configuration = saved["criteria"]["campaign_configuration"]
        exported = self.exported_campaign_payload()

        self.assertEqual(exported["schema_version"], 2)
        exported_search, = exported["settings"]["search_profiles"]
        self.assertEqual(exported_search["name"], CAMPAIGN_NAME)
        self.assertEqual(exported_search["criteria"]["campaign_configuration"], configuration)
        self.assertEqual(exported_search["criteria"]["include_titles"], ["Systems Engineer"])
        self.assertNotIn("id", exported_search)
        self.assertNotIn("profile_id", exported_search)
        self.assertEqual(exported["settings"]["automation_rules"], [{
            "kind": "scheduled_search", "search_profile_name": CAMPAIGN_NAME,
            "enabled": True, "interval_seconds": 1800,
        }])
        self.assertEqual(exported["settings"]["source_configuration"][0]["source_ids"],
                         [self.source_id])
        self.assertIs(configuration["automation_policy"]["external_submission_enabled"], False)
        self.assertIs(configuration["automation_policy"]["require_user_review"], True)

        imported = self.client(self.target).post(
            "/profiles/fixture/settings/import", json=exported,
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json(), {
            "imported_count": 1, "search_profile_count": 1,
            "automation_rule_count": 1, "source_configuration_count": 1,
        })
        target_search, = list_search_profiles(self.target, "fixture")
        self.assertEqual(target_search["name"], CAMPAIGN_NAME)
        self.assertEqual(target_search["source_ids"], [self.source_id])
        self.assertEqual(
            target_search["criteria"]["campaign_configuration"], configuration,
        )
        self.assertEqual(export_settings(self.target, "fixture"), exported)

        self.target.engine.dispose()
        reopened = self.open_store("target")
        self.assertEqual(export_settings(reopened, "fixture"), exported)
        profile_version = reopened.profile("fixture")["version"]
        scheduled = schedule_due_search_profiles(reopened, self.at)
        self.assertEqual(len(scheduled["scheduled"]), 1, scheduled)
        queued, = scheduled["scheduled"]
        self.assertEqual(queued["search_profile_id"], target_search["id"])
        with reopened.engine.connect() as connection:
            params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == queued["operation_id"],
            )).scalar_one()
        self.assertEqual(params["profile_version"], profile_version)
        self.assertEqual(
            params["campaign_snapshot"]["criteria"]["campaign_configuration"],
            configuration,
        )
        self.assertEqual(schedule_due_search_profiles(reopened, self.at)["scheduled"], [])

    def test_editable_campaign_import_recomputes_version_for_imported_sources(self):
        original = self.save_campaign()["criteria"]["campaign_configuration"]
        payload = deepcopy(self.exported_campaign_payload())
        portable = payload["settings"]["search_profiles"][0]["criteria"]
        editable = deepcopy(CAMPAIGN_SETTINGS)
        editable["limits"]["daily"] = 9
        portable["campaign_configuration"] = editable

        imported = self.client(self.target).post(
            "/profiles/fixture/settings/import", json=payload,
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        target_search, = list_search_profiles(self.target, "fixture")
        configuration = target_search["criteria"]["campaign_configuration"]
        self.assertEqual(configuration["limits"]["daily"], 9)
        self.assertNotEqual(
            configuration["configuration_version"],
            original["configuration_version"],
        )
        effective_criteria = {
            key: value for key, value in target_search["criteria"].items()
            if key != "campaign_configuration"
        }
        self.assertEqual(validate_campaign_configuration(
            configuration,
            criteria=effective_criteria,
            source_ids=target_search["source_ids"],
        ), configuration)
        scheduled = schedule_due_search_profiles(self.target, self.at)
        self.assertEqual(len(scheduled["scheduled"]), 1, scheduled)

    def test_invalid_campaign_import_is_rejected_atomically(self):
        self.save_campaign()
        exported = self.exported_campaign_payload()
        before = export_settings(self.target, "fixture")
        cases = []
        wrong_version = deepcopy(exported)
        wrong_version["settings"]["search_profiles"][0]["criteria"][
            "campaign_configuration"]["configuration_version"] = (
                "sha256:" + "a" * 64
            )
        cases.append(("stale version", wrong_version))
        forbidden = deepcopy(exported)
        forbidden["settings"]["search_profiles"][0]["criteria"][
            "campaign_configuration"]["automation_policy"
        ]["external_submission_enabled"] = True
        cases.append(("forbidden submission", forbidden))
        invalid_limits = deepcopy(exported)
        invalid_limits["settings"]["search_profiles"][0]["criteria"][
            "campaign_configuration"]["limits"
        ]["daily"] = True
        cases.append(("invalid limit", invalid_limits))
        malformed = deepcopy(exported)
        malformed["settings"]["search_profiles"][0]["criteria"][
            "campaign_configuration"
        ] = []
        cases.append(("malformed container", malformed))
        criteria_mismatch = deepcopy(exported)
        criteria_mismatch["settings"]["search_profiles"][0]["criteria"][
            "include_titles"
        ] = ["Different Role"]
        cases.append(("criteria digest mismatch", criteria_mismatch))
        for policy, field, value in (
            ("document_policy", "require_user_review", 1),
            ("automation_policy", "require_user_review", 1),
            ("automation_policy", "external_submission_enabled", 0),
            ("automation_policy", "allow_scheduled_discovery", 1),
        ):
            payload = deepcopy(exported)
            payload["settings"]["search_profiles"][0]["criteria"][
                "campaign_configuration"][policy][field] = value
            cases.append((f"integer {policy}.{field}", payload))

        for label, payload in cases:
            with self.subTest(case=label):
                response = self.client(self.target).post(
                    "/profiles/fixture/settings/import", json=payload,
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(export_settings(self.target, "fixture"), before)
                self.assertEqual(list_search_profiles(self.target, "fixture"), [])

    def test_export_rejects_stored_campaign_configuration_with_stale_digest(self):
        self.save_campaign()
        with self.source.engine.begin() as connection:
            row = connection.execute(select(
                m.search_profiles.c.id, m.search_profiles.c.criteria,
            ).where(m.search_profiles.c.id == CAMPAIGN_ID)).mappings().one()
            criteria = dict(row["criteria"])
            configuration = dict(criteria["campaign_configuration"])
            configuration["configuration_version"] = "sha256:" + "b" * 64
            criteria["campaign_configuration"] = configuration
            connection.execute(m.search_profiles.update().where(
                m.search_profiles.c.id == row["id"],
            ).values(criteria=criteria))

        response = self.client(self.source).get("/profiles/fixture/settings/export")
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "Settings export is unavailable")

    def test_export_rejects_integer_boolean_in_stored_policy(self):
        self.save_campaign()
        for policy, field, value in (
            ("document_policy", "require_user_review", 1),
            ("automation_policy", "require_user_review", 1),
            ("automation_policy", "external_submission_enabled", 0),
            ("automation_policy", "allow_scheduled_discovery", 1),
        ):
            with self.subTest(policy=policy, field=field):
                with self.source.engine.begin() as connection:
                    row = connection.execute(select(m.search_profiles.c.criteria).where(
                        m.search_profiles.c.id == CAMPAIGN_ID,
                    )).scalar_one()
                    criteria = deepcopy(row)
                    config = criteria["campaign_configuration"]
                    # Restore all boolean values before testing the next field.
                    config["document_policy"]["require_user_review"] = True
                    config["automation_policy"].update(
                        require_user_review=True, external_submission_enabled=False,
                        allow_scheduled_discovery=True,
                    )
                    config[policy][field] = value
                    connection.execute(m.search_profiles.update().where(
                        m.search_profiles.c.id == CAMPAIGN_ID,
                    ).values(criteria=criteria))
                response = self.client(self.source).get("/profiles/fixture/settings/export")
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(response.json()["detail"], "Settings export is unavailable")

    def test_reopen_then_edit_preserves_prior_snapshot_and_replay_blocks_stale_campaign(self):
        self.save_campaign()
        exported = deepcopy(self.exported_campaign_payload())
        imported = self.client(self.target).post(
            "/profiles/fixture/settings/import", json=exported,
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        imported_search = list_search_profiles(self.target, "fixture")[0]
        imported_id = imported_search["id"]
        original = imported_search["criteria"]["campaign_configuration"]

        self.target.engine.dispose()
        self.target = self.open_store("target")
        scheduled = schedule_due_search_profiles(self.target, self.at)
        queued, = scheduled["scheduled"]
        queued_operation_id = queued["operation_id"]
        with self.target.engine.connect() as connection:
            queued_params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == queued_operation_id,
            )).scalar_one()
        self.assertEqual(
            queued_params["campaign_snapshot"]["criteria"]["campaign_configuration"],
            original,
        )

        edited = self.client(self.target).put("/search-profiles", json={
            "id": imported_id,
            "profile_id": "fixture",
            "name": CAMPAIGN_NAME,
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "campaign_configuration": {
                **CAMPAIGN_SETTINGS,
                "limits": {"hourly": 4, "daily": 3, "company": 2},
            },
        })
        self.assertEqual(edited.status_code, 200, edited.text)
        updated = get_search_profile(self.target, imported_id)["criteria"][
            "campaign_configuration"
        ]
        self.assertNotEqual(
            updated["configuration_version"], original["configuration_version"],
        )
        self.assertEqual(updated["limits"]["daily"], 3)

        self.target.engine.dispose()
        self.target = self.open_store("target")
        reopened_export = export_settings(self.target, "fixture")
        reopened_campaign = reopened_export["settings"]["search_profiles"][0][
            "criteria"
        ]["campaign_configuration"]
        self.assertEqual(reopened_campaign, updated)
        with self.target.engine.connect() as connection:
            persisted_params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == queued_operation_id,
            )).scalar_one()
        self.assertEqual(
            persisted_params["campaign_snapshot"]["criteria"]["campaign_configuration"],
            original,
        )

        environment = {
            "MJOBS_DATABASE_URL": self.target.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with patch.dict(os.environ, environment), \
                patch("workers.tasks.revalidate_browser_discovery_admission") as browser, \
                patch("workers.tasks.record_running_operation_progress") as progress, \
                patch("workers.tasks.collect_source") as collect:
            replayed = execute_operation(queued_operation_id)
        self.assertEqual(replayed["status"], "BLOCKED", replayed)
        self.assertEqual(
            replayed["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
        )
        browser.assert_not_called()
        progress.assert_not_called()
        collect.assert_not_called()
        self.assertEqual(schedule_due_search_profiles(self.target, self.at)["scheduled"], [])

    def test_import_replacing_owned_campaign_fences_stale_queue_and_keeps_lineage(self):
        self.target.save_profile({
            **deepcopy(PROFILE), "id": "other", "email": "other@example.test",
        })
        target_source_id = configure_source(
            self.target, "campaign-transfer-source", poll_interval=300, jitter_seconds=0,
        )
        self.assertEqual(target_source_id, self.source_id)
        target_client = self.client(self.target)
        saved = target_client.put("/search-profiles", json={
            "id": "owned-campaign-459",
            "profile_id": "fixture",
            "name": CAMPAIGN_NAME,
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 1800},
            "campaign_configuration": {
                **CAMPAIGN_SETTINGS,
                "limits": {"hourly": 4, "daily": 7, "company": 2},
            },
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        other_saved = target_client.put("/search-profiles", json={
            "id": "other-campaign-459",
            "profile_id": "other",
            "name": "Other campaign",
            "enabled": True,
            "include_titles": ["Other Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [self.source_id],
            "scheduler": {"enabled": False, "interval_seconds": 1800},
            "campaign_configuration": {
                **CAMPAIGN_SETTINGS,
                "limits": {"hourly": 2, "daily": 3, "company": 1},
            },
        })
        self.assertEqual(other_saved.status_code, 200, other_saved.text)
        scheduled = schedule_due_search_profiles(self.target, self.at)
        queued, = scheduled["scheduled"]
        queued_operation_id = queued["operation_id"]
        with self.target.engine.connect() as connection:
            queued_params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == queued_operation_id,
            )).scalar_one()
        old_configuration = queued_params["campaign_snapshot"]["criteria"][
            "campaign_configuration"
        ]
        other_search_before = list_search_profiles(self.target, "other")[0]
        other_before = export_settings(self.target, "other")

        source_client = self.client(self.source)
        restrictive = {
            "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
            "automation_policy": {"allow_scheduled_discovery": False},
            "limits": {"hourly": 1, "daily": 1, "company": 1},
        }
        saved = source_client.put("/search-profiles", json={
            "id": "source-campaign-459",
            "profile_id": "fixture",
            "name": CAMPAIGN_NAME,
            "enabled": True,
            "include_titles": ["Systems Engineer"],
            "remote": "ANY",
            "employment_types": [],
            "source_ids": [],
            "scheduler": {"enabled": True, "interval_seconds": 1800},
            "campaign_configuration": restrictive,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        exported_response = source_client.get("/profiles/fixture/settings/export")
        self.assertEqual(exported_response.status_code, 200, exported_response.text)
        exported = exported_response.json()
        self.assertEqual(
            exported["settings"]["source_configuration"][0]["source_ids"], [],
        )

        imported = target_client.post(
            "/profiles/fixture/settings/import", json=exported,
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        replacement, = list_search_profiles(self.target, "fixture")
        self.assertEqual(replacement["name"], CAMPAIGN_NAME)
        self.assertEqual(replacement["id"], "owned-campaign-459")
        new_configuration = replacement["criteria"]["campaign_configuration"]
        self.assertNotEqual(
            new_configuration["configuration_version"],
            old_configuration["configuration_version"],
        )
        self.assertEqual(new_configuration["automation_policy"], {
            "allow_scheduled_discovery": False,
            "require_user_review": True,
            "external_submission_enabled": False,
        })
        self.assertEqual(replacement["source_ids"], [])

        self.target.engine.dispose()
        self.target = self.open_store("target")
        self.assertEqual(export_settings(self.target, "other"), other_before)
        self.assertEqual(
            list_search_profiles(self.target, "other"), [other_search_before],
        )
        reopened, = list_search_profiles(self.target, "fixture")
        self.assertEqual(
            reopened["criteria"]["campaign_configuration"], new_configuration,
        )
        with self.target.engine.connect() as connection:
            persisted_params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == queued_operation_id,
            )).scalar_one()
        self.assertEqual(
            persisted_params["campaign_snapshot"]["criteria"]["campaign_configuration"],
            old_configuration,
        )

        environment = {
            "MJOBS_DATABASE_URL": self.target.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with patch.dict(os.environ, environment), \
                patch("workers.tasks.revalidate_browser_discovery_admission") as browser, \
                patch("workers.tasks.record_running_operation_progress") as progress, \
                patch("workers.tasks.collect_source") as collect:
            replayed = execute_operation(queued_operation_id)
        self.assertEqual(replayed["status"], "BLOCKED", replayed)
        self.assertEqual(
            replayed["error_category"], "DISCOVER_CAMPAIGN_SNAPSHOT_INVALID",
        )
        browser.assert_not_called()
        progress.assert_not_called()
        collect.assert_not_called()
        history = list_search_history(
            self.target, "fixture",
            search_profile_id="owned-campaign-459",
        )["runs"]
        self.assertEqual(len(history), 1, history)
        self.assertEqual(history[0]["status"], "FAILED")
        self.assertEqual(history[0]["campaign_id"], "owned-campaign-459")
        self.assertEqual(
            history[0]["campaign_snapshot"]["criteria"]["campaign_configuration"],
            old_configuration,
        )
        self.assertEqual(export_settings(self.target, "other"), other_before)


if __name__ == "__main__":
    unittest.main()
