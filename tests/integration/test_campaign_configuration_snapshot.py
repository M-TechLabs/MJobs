"""The saved-search operation snapshot carries versioned campaign policy metadata."""
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.discovery.sources.collect import configure_source
from tests.integration.test_spine import PROFILE


class CampaignConfigurationSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-campaign-snapshot-")
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'campaign.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.source_id = configure_source(self.store, "campaign-board", provider="greenhouse")
        self.app = create_app(
            self.store, "http://127.0.0.1:8090", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def test_existing_collect_snapshot_contract_carries_exact_versioned_campaign_settings(self):
        save_search_profile(self.store, {
            "id": "campaign-snapshot", "profile_id": "fixture", "name": "Synthetic roles",
            "include_titles": ["Systems Engineer"], "source_ids": [self.source_id],
            "scheduler": {"enabled": True, "interval_seconds": 3600},
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "automation_policy": {"allow_scheduled_discovery": True},
                "limits": {"hourly": 5, "daily": 10, "company": 1},
            },
        })
        saved = get_search_profile(self.store, "campaign-snapshot")

        with TestClient(self.app) as client:
            response = client.post(f"/sources/{self.source_id}/collect", json={
                "profile_id": "fixture", "request_id": "campaign-versioned-snapshot",
                "search_profile_id": "campaign-snapshot",
            })

        self.assertEqual(response.status_code, 202, response.text)
        with self.store.engine.connect() as connection:
            params = connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == response.json()["operation_id"],
            )).scalar_one()
        snapshot = params["campaign_snapshot"]
        self.assertEqual(set(snapshot), {"id", "name", "criteria", "source_ids", "updated_at"})
        self.assertEqual(snapshot["criteria"], saved["criteria"])
        configuration = snapshot["criteria"]["campaign_configuration"]
        self.assertRegex(configuration["configuration_version"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(configuration["document_policy"]["mode"], "USER_REQUESTED_REVIEWED_DRAFTS")
        self.assertIs(configuration["document_policy"]["require_user_review"], True)
        self.assertIs(configuration["automation_policy"]["external_submission_enabled"], False)
        self.assertIs(configuration["automation_policy"]["require_user_review"], True)


    def test_mounted_put_retains_legacy_omission_and_rejects_campaign_authority(self):
        legacy = {"id": "legacy-campaign", "profile_id": "fixture", "name": "Legacy roles"}
        configured = {
            **legacy, "id": "configured-campaign", "name": "Configured roles",
            "campaign_configuration": {"limits": {"daily": 10}},
        }
        with TestClient(self.app) as client:
            for search in (legacy, configured):
                saved = client.put("/search-profiles", json=search)
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json(), {"id": search["id"]})

            original = get_search_profile(self.store, configured["id"])["criteria"]["campaign_configuration"]
            self.assertEqual(original["limits"]["daily"], 10)
            self.assertFalse(original["automation_policy"]["external_submission_enabled"])

            for search in (legacy, configured):
                rename = {key: search[key] for key in ("id", "profile_id")}
                renamed = client.put("/search-profiles", json={**rename, "name": f"{search['name']} renamed"})
                self.assertEqual(renamed.status_code, 200, renamed.text)

            forbidden = {
                **configured,
                "campaign_configuration": {"automation_policy": {"external_submission_enabled": True}},
            }
            refusal = client.put("/search-profiles", json=forbidden)
            self.assertEqual(refusal.status_code, 422, refusal.text)

        self.assertNotIn("campaign_configuration", get_search_profile(self.store, legacy["id"])["criteria"])
        saved = get_search_profile(self.store, configured["id"])
        self.assertEqual(saved["name"], "Configured roles renamed")
        self.assertEqual(saved["criteria"]["campaign_configuration"], original)

if __name__ == "__main__":
    unittest.main()
