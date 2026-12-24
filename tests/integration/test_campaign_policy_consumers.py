"""Synthetic #459 document-preparation policy consumer checks."""
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.discovery.search_profiles import save_search_profile
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class CampaignPolicyConsumerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-campaign-policy-consumer-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'consumer.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))

    def test_explicit_campaign_document_preparation_binds_enabled_profile_policy(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        jobs = self.store.jobs("fixture")
        self.assertTrue(jobs)
        save_search_profile(self.store, {
            "id": "campaign-document-policy", "profile_id": "fixture",
            "name": "Document policy campaign", "enabled": True,
            "include_titles": ["Systems Engineer"], "source_ids": [],
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "limits": {"company": 1},
            },
        })

        application_id = prepare(
            self.store, jobs[0]["id"], "fixture", self.root,
            campaign_id="campaign-document-policy",
        )
        with self.store.engine.connect() as connection:
            receipts = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).scalars().all()
        self.assertTrue(receipts)
        config = receipts[-1]["preparation_config"]
        self.assertEqual(config["campaign_id"], "campaign-document-policy")
        self.assertRegex(config["campaign_configuration_version"], r"^sha256:[0-9a-f]{64}$")

    def test_identical_reprepare_with_new_campaign_link_records_campaign_receipt(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        jobs = self.store.jobs("fixture")
        self.assertTrue(jobs)
        save_search_profile(self.store, {
            "id": "campaign-document-policy", "profile_id": "fixture",
            "name": "Document policy campaign", "enabled": True,
            "include_titles": ["Systems Engineer"], "source_ids": [],
            "campaign_configuration": {
                "document_policy": {"mode": "USER_REQUESTED_REVIEWED_DRAFTS"},
                "limits": {"company": 1},
            },
        })

        application_id = prepare(self.store, jobs[0]["id"], "fixture", self.root)
        # Same inputs, now linked to the campaign: the unchanged-document early
        # return must not drop the campaign link.
        relinked_id = prepare(
            self.store, jobs[0]["id"], "fixture", self.root,
            campaign_id="campaign-document-policy",
        )
        self.assertEqual(relinked_id, application_id)
        with self.store.engine.connect() as connection:
            receipts = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).scalars().all()
        self.assertTrue(receipts)
        config = receipts[0]["preparation_config"]
        self.assertEqual(config["campaign_id"], "campaign-document-policy")
        self.assertRegex(config["campaign_configuration_version"], r"^sha256:[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
