"""Deterministic, restrictive versioning for saved-search campaign settings."""
import copy
from pathlib import Path
import tempfile
import unittest

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store

from services.discovery.campaign_configuration import (
    build_campaign_configuration,
    effective_campaign_actions,
    effective_campaign_limits,
    normalize_campaign_settings,
    validate_campaign_configuration,
)
from services.discovery.search_history import list_search_history, record_search_history
from services.discovery.search_profiles import get_search_profile, save_search_profile


BASE_CRITERIA = {
    "include_titles": ["Systems Engineer"],
    "remote": "REQUIRED",
    "scheduler": {"enabled": True, "interval_seconds": 3600},
}
BASE_SETTINGS = {
    "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
    "automation_policy": {"allow_scheduled_discovery": True},
    "limits": {"hourly": 10, "daily": 20, "company": 2},
}


class CampaignConfigurationTests(unittest.TestCase):
    def test_configuration_version_is_deterministic_for_equivalent_mapping_and_source_order(self):
        first = build_campaign_configuration(BASE_CRITERIA, ["board-b", "board-a"], BASE_SETTINGS)
        reordered = build_campaign_configuration({
            "scheduler": {"interval_seconds": 3600, "enabled": True},
            "remote": "REQUIRED", "include_titles": ["Systems Engineer"],
        }, ["board-a", "board-b"], {
            "limits": {"company": 2, "daily": 20, "hourly": 10},
            "automation_policy": {"allow_scheduled_discovery": True},
            "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
        })

        self.assertEqual(first, reordered)
        self.assertRegex(first["configuration_version"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(first["schema_version"], 1)
        self.assertIs(first["automation_policy"]["external_submission_enabled"], False)
        self.assertIs(first["automation_policy"]["require_user_review"], True)

    def test_effective_search_policy_changes_produce_new_versions(self):
        original = build_campaign_configuration(BASE_CRITERIA, ["board-a"], BASE_SETTINGS)
        variants = [
            build_campaign_configuration({**BASE_CRITERIA, "remote": "ANY"}, ["board-a"], BASE_SETTINGS),
            build_campaign_configuration(BASE_CRITERIA, ["board-b"], BASE_SETTINGS),
            build_campaign_configuration(BASE_CRITERIA, ["board-a"], {
                **BASE_SETTINGS, "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
            }),
            build_campaign_configuration(BASE_CRITERIA, ["board-a"], {
                **BASE_SETTINGS, "automation_policy": {"allow_scheduled_discovery": False},
            }),
            build_campaign_configuration(BASE_CRITERIA, ["board-a"], {
                **BASE_SETTINGS, "limits": {"hourly": 9, "daily": 20, "company": 2},
            }),
        ]
        self.assertTrue(all(item["configuration_version"] != original["configuration_version"]
                            for item in variants))

    def test_building_an_edited_configuration_does_not_rewrite_the_old_snapshot(self):
        criteria = copy.deepcopy(BASE_CRITERIA)
        old_snapshot = build_campaign_configuration(criteria, ["board-a"], BASE_SETTINGS)
        old_snapshot_copy = copy.deepcopy(old_snapshot)

        criteria["include_titles"] = ["Network Engineer"]
        new_snapshot = build_campaign_configuration(criteria, ["board-a"], BASE_SETTINGS)

        self.assertEqual(old_snapshot, old_snapshot_copy)
        self.assertNotEqual(new_snapshot["configuration_version"], old_snapshot["configuration_version"])
        self.assertEqual(old_snapshot["document_policy"]["mode"], "APPROVED_PROFILE_ONLY")

    def test_legacy_criteria_without_policy_metadata_gets_safe_defaults(self):
        configuration = build_campaign_configuration(BASE_CRITERIA, ["board-a"])
        self.assertEqual(configuration["document_policy"], {
            "mode": "APPROVED_PROFILE_ONLY", "require_user_review": True,
        })
        self.assertEqual(configuration["automation_policy"], {
            "allow_scheduled_discovery": False,
            "require_user_review": True,
            "external_submission_enabled": False,
        })
        self.assertEqual(configuration["limits"], {"hourly": None, "daily": None, "company": None})

    def test_durable_configuration_revalidates_version_and_fixed_safety_invariants(self):
        configuration = build_campaign_configuration(BASE_CRITERIA, ["board-a"], BASE_SETTINGS)
        self.assertEqual(validate_campaign_configuration(
            configuration, criteria=BASE_CRITERIA, source_ids=["board-a"],
        ), configuration)

        for invalid in (
            {**configuration, "configuration_version": "sha256:" + "0" * 64},
            {**configuration, "automation_policy": {
                **configuration["automation_policy"], "external_submission_enabled": True,
            }},
            {**configuration, "automation_policy": {
                **configuration["automation_policy"], "require_user_review": False,
            }},
            {**configuration, "automation_policy": {
                **configuration["automation_policy"], "extra_action": "SUBMIT_APPLICATION",
            }},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    validate_campaign_configuration(invalid, criteria=BASE_CRITERIA, source_ids=["board-a"])

    def test_invalid_policy_fields_and_limits_are_rejected(self):
        invalid = [
            {"document_policy": {"mode": "AUTO_GENERATE"}},
            {"document_policy": {"mode": "APPROVED_PROFILE_ONLY", "allow_auto_generation": True}},
            {"document_policy": {"mode": "APPROVED_PROFILE_ONLY", "require_user_review": False}},
            {"automation_policy": {"allow_scheduled_discovery": 1}},
            {"automation_policy": {"allow_scheduled_discovery": True, "actions": ["SUBMIT_APPLICATION"]}},
            {"automation_policy": {"external_submission_enabled": True}},
            {"limits": {"daily": True}},
            {"limits": {"company": 101}},
            {"unknown_policy": {}},
        ]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_campaign_settings(value)

    def test_document_mode_requires_a_string_and_malformed_json_arrays_use_value_errors(self):
        for mode in ([], ["APPROVED_PROFILE_ONLY"], {}, 1, None):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(ValueError, "Campaign document policy is invalid"):
                    normalize_campaign_settings({"document_policy": {"mode": mode}})
        for value in ([], {"document_policy": []}, {"campaign_configuration": []}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_campaign_settings(value)

    def test_campaign_actions_intersect_global_permission_and_saved_schedule(self):
        configuration = build_campaign_configuration(BASE_CRITERIA, ["board-a"], BASE_SETTINGS)
        self.assertEqual(effective_campaign_actions(
            configuration, criteria=BASE_CRITERIA, source_ids=["board-a"],
            global_allowed_actions={"DISCOVER", "SUBMIT_APPLICATION"}, scheduler_enabled=True,
        ), ("DISCOVER",))
        self.assertEqual(effective_campaign_actions(
            configuration, criteria=BASE_CRITERIA, source_ids=["board-a"],
            global_allowed_actions={"SUBMIT_APPLICATION"}, scheduler_enabled=True,
        ), ())
        self.assertEqual(effective_campaign_actions(
            configuration, criteria=BASE_CRITERIA, source_ids=["board-a"],
            global_allowed_actions={"DISCOVER"}, scheduler_enabled=False,
        ), ())
        self.assertEqual(effective_campaign_actions(
            configuration,
            criteria={**BASE_CRITERIA, "scheduler": {"enabled": False, "interval_seconds": 3600}},
            source_ids=["board-a"], global_allowed_actions={"DISCOVER"}, scheduler_enabled=True,
        ), ())

        restricted = build_campaign_configuration(BASE_CRITERIA, ["board-a"], {
            **BASE_SETTINGS, "automation_policy": {"allow_scheduled_discovery": False},
        })
        self.assertEqual(effective_campaign_actions(
            restricted, criteria=BASE_CRITERIA, source_ids=["board-a"],
            global_allowed_actions={"DISCOVER"}, scheduler_enabled=True,
        ), ())
        self.assertEqual(effective_campaign_actions(
            {**configuration, "automation_policy": {
                **configuration["automation_policy"], "external_submission_enabled": True,
            }},
            criteria=BASE_CRITERIA, source_ids=["board-a"],
            global_allowed_actions={"DISCOVER"}, scheduler_enabled=True,
        ), ())
        self.assertEqual(effective_campaign_actions(
            {key: value for key, value in configuration.items() if key != "configuration_version"},
            criteria=BASE_CRITERIA, source_ids=["board-a"],
            global_allowed_actions={"DISCOVER"}, scheduler_enabled=True,
        ), ())

    def test_effective_limits_use_the_more_restrictive_campaign_or_global_value(self):
        self.assertEqual(effective_campaign_limits(
            {"hourly": 12, "daily": None, "company": 1},
            {"hourly": 10, "daily": 5, "company": 3},
        ), {"hourly": 10, "daily": 5, "company": 1})
        self.assertEqual(effective_campaign_limits(
            {"hourly": None, "daily": None, "company": None},
            {"hourly": 10, "daily": 5, "company": 3},
        ), {"hourly": 10, "daily": 5, "company": 3})
        with self.assertRaises(ValueError):
            effective_campaign_limits({"daily": 1000}, {"daily": 5})


class CampaignConfigurationPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-campaign-configuration-")
        self.database = Path(self.directory.name) / "campaign.db"
        self.store = Store(f"sqlite:///{self.database.as_posix()}")
        self.store.migrate()
        self.store.save_profile({
            "id": "campaign-profile", "name": "Synthetic profile",
            "email": "campaign@example.test", "answers": [], "facts": [],
        })

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def save_campaign(self, **overrides):
        return save_search_profile(self.store, {
            "id": "campaign-1", "profile_id": "campaign-profile", "name": "Systems roles",
            "include_titles": ["Systems Engineer"], "source_ids": [],
            "campaign_configuration": BASE_SETTINGS, **overrides,
        })

    def snapshot_for_campaign(self):
        campaign = get_search_profile(self.store, "campaign-1")
        configuration = build_campaign_configuration(campaign["criteria"], campaign["source_ids"])
        return campaign, {
            "id": campaign["id"], "name": campaign["name"],
            "criteria": campaign["criteria"], "source_ids": campaign["source_ids"],
            "updated_at": campaign["updated_at"],
        }, configuration

    def record_campaign_run(self, snapshot, *, profile_version="__omit__"):
        run = {
            "run_id": "campaign-run-1", "profile_id": "campaign-profile",
            "search_profile_id": "campaign-1", "campaign_id": "campaign-1",
            "source": "synthetic-source", "query": "systems engineer",
            "filters": {"remote": "REQUIRED"},
            "started_at": "2026-12-14T08:00:00Z", "finished_at": "2026-12-14T08:00:01Z",
            "status": "COMPLETED", "results": 1, "new_jobs": 1,
            "duplicates": 0, "errors": [], "campaign_snapshot": snapshot,
        }
        if profile_version != "__omit__":
            run["profile_version"] = profile_version
        return record_search_history(self.store, run)

    def test_profile_version_is_persisted_with_campaign_snapshot_and_validated(self):
        self.save_campaign()
        _, snapshot, _ = self.snapshot_for_campaign()
        version = self.store.profile("campaign-profile")["version"]
        recorded = self.record_campaign_run(snapshot, profile_version=version)
        self.assertEqual(recorded["profile_version"], version)
        runs = list_search_history(
            self.store, "campaign-profile", search_profile_id="campaign-1",
        )["runs"]
        self.assertEqual(runs[0]["profile_version"], version)

        for invalid in ("", "A" * 64, "0" * 63, None, 123, ["0" * 64]):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(
                        ValueError, "SEARCH_HISTORY_PROFILE_VERSION_INVALID"):
                    self.record_campaign_run(snapshot, profile_version=invalid)

    def test_save_persists_configuration_and_partial_edits_preserve_it(self):
        self.save_campaign()
        before = get_search_profile(self.store, "campaign-1")
        stored_config = before["criteria"]["campaign_configuration"]
        self.assertEqual(stored_config["document_policy"]["mode"], "APPROVED_PROFILE_ONLY")
        self.assertIs(stored_config["automation_policy"]["external_submission_enabled"], False)

        save_search_profile(self.store, {
            "id": "campaign-1", "profile_id": "campaign-profile", "name": "Systems roles revised",
            "remote": "REQUIRED",
        })
        after = get_search_profile(self.store, "campaign-1")
        updated_config = after["criteria"]["campaign_configuration"]
        self.assertEqual(updated_config["document_policy"], stored_config["document_policy"])
        self.assertEqual(updated_config["automation_policy"], stored_config["automation_policy"])
        self.assertEqual(updated_config["limits"], stored_config["limits"])
        self.assertNotEqual(updated_config["configuration_version"], stored_config["configuration_version"])
        self.assertEqual(after["criteria"]["remote"], "REQUIRED")

    def test_versioned_run_snapshot_survives_search_policy_edit_and_database_reopen(self):
        self.save_campaign()
        campaign, old_snapshot, old_configuration = self.snapshot_for_campaign()
        old_run = self.record_campaign_run(old_snapshot)
        original_version = old_configuration["configuration_version"]

        save_search_profile(self.store, {
            "id": "campaign-1", "profile_id": "campaign-profile", "name": "Network roles",
            "include_titles": ["Network Engineer"],
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "automation_policy": {"allow_scheduled_discovery": False},
                "limits": {"hourly": 5, "daily": 10, "company": 1},
            },
        })
        updated, new_snapshot, new_configuration = self.snapshot_for_campaign()
        self.assertNotEqual(
            new_configuration["configuration_version"], original_version,
        )

        reopened = Store(f"sqlite:///{self.database.as_posix()}")
        try:
            history = list_search_history(reopened, "campaign-profile", search_profile_id="campaign-1")
            persisted_run, = history["runs"]
            current = get_search_profile(reopened, "campaign-1")
        finally:
            reopened.engine.dispose()

        self.assertEqual(
            persisted_run["campaign_snapshot"]["criteria"]["campaign_configuration"],
            old_configuration,
        )
        self.assertEqual(persisted_run["campaign_snapshot"]["criteria"], campaign["criteria"])
        self.assertEqual(current["criteria"]["campaign_configuration"]["document_policy"]["mode"],
                         "USER_REQUESTED_REVIEWED_DRAFTS")
        self.assertNotEqual(updated["updated_at"], campaign["updated_at"])

    def test_invalid_user_policy_never_persists(self):
        with self.assertRaises(ValueError):
            self.save_campaign(campaign_configuration={
                "document_policy": {"mode": "APPROVED_PROFILE_ONLY"},
                "automation_policy": {"external_submission_enabled": True},
            })
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.search_profiles.c.id)).all()
        self.assertEqual(rows, [])

    def test_legacy_campaign_snapshot_remains_readable_without_configuration(self):
        self.save_campaign()
        campaign = get_search_profile(self.store, "campaign-1")
        legacy = {
            "id": "campaign-1", "name": campaign["name"],
            "criteria": {key: value for key, value in campaign["criteria"].items()
                         if key != "campaign_configuration"},
            "source_ids": [], "updated_at": campaign["updated_at"],
        }
        self.record_campaign_run(legacy)
        stored = list_search_history(self.store, "campaign-profile", search_profile_id="campaign-1")["runs"]
        self.assertNotIn("configuration", stored[0]["campaign_snapshot"])

    def test_versioned_snapshot_rejects_criteria_that_no_longer_matches_its_digest(self):
        self.save_campaign()
        _, snapshot, _ = self.snapshot_for_campaign()
        snapshot["criteria"]["remote"] = "EXCLUDED"

        with self.assertRaisesRegex(ValueError, "SEARCH_HISTORY_CAMPAIGN_SNAPSHOT_INVALID"):
            self.record_campaign_run(snapshot)
        self.assertEqual(
            list_search_history(self.store, "campaign-profile", search_profile_id="campaign-1")["runs"],
            [],
        )

    def test_omitted_configuration_preserves_saved_settings_and_prior_history(self):
        self.save_campaign()
        campaign, snapshot, configuration = self.snapshot_for_campaign()
        self.record_campaign_run(snapshot)

        save_search_profile(self.store, {
            "id": "campaign-1", "profile_id": "campaign-profile", "name": "Systems roles renamed",
        })

        reopened = Store(f"sqlite:///{self.database.as_posix()}")
        try:
            current = get_search_profile(reopened, "campaign-1")
            runs = list_search_history(
                reopened, "campaign-profile", search_profile_id="campaign-1",
            )["runs"]
        finally:
            reopened.engine.dispose()

        self.assertEqual(current["criteria"]["campaign_configuration"], configuration)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["campaign_snapshot"]["criteria"], campaign["criteria"])
        self.assertEqual(runs[0]["campaign_snapshot"]["name"], "Systems roles")

    def test_legacy_search_without_configuration_remains_editable_and_history_readable(self):
        save_search_profile(self.store, {
            "id": "campaign-1", "profile_id": "campaign-profile", "name": "Legacy roles",
            "include_titles": ["Systems Engineer"], "source_ids": [],
        })
        legacy = get_search_profile(self.store, "campaign-1")
        self.assertNotIn("campaign_configuration", legacy["criteria"])
        default_configuration = build_campaign_configuration(legacy["criteria"], legacy["source_ids"])
        self.assertEqual(default_configuration["document_policy"]["mode"], "APPROVED_PROFILE_ONLY")
        self.assertIs(default_configuration["automation_policy"]["external_submission_enabled"], False)

        save_search_profile(self.store, {
            "id": "campaign-1", "profile_id": "campaign-profile", "name": "Legacy roles edited",
        })
        edited = get_search_profile(self.store, "campaign-1")
        self.assertNotIn("campaign_configuration", edited["criteria"])
        snapshot = {
            "id": "campaign-1", "name": edited["name"], "criteria": edited["criteria"],
            "source_ids": edited["source_ids"], "updated_at": edited["updated_at"],
        }
        self.record_campaign_run(snapshot)
        runs = list_search_history(
            self.store, "campaign-profile", search_profile_id="campaign-1",
        )["runs"]
        self.assertNotIn("campaign_configuration", runs[0]["campaign_snapshot"]["criteria"])

    def test_history_maps_malformed_campaign_json_arrays_to_snapshot_validation_error(self):
        self.save_campaign()
        for replacement in (
            {"document_policy": {"mode": []}},
            [],
        ):
            with self.subTest(replacement=replacement):
                _, snapshot, _ = self.snapshot_for_campaign()
                snapshot["criteria"]["campaign_configuration"] = replacement
                with self.assertRaisesRegex(ValueError, "SEARCH_HISTORY_CAMPAIGN_SNAPSHOT_INVALID"):
                    self.record_campaign_run(snapshot)


if __name__ == "__main__":
    unittest.main()
