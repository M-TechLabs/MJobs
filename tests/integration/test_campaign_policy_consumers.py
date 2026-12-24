"""Synthetic #459 document-preparation policy consumer checks."""
from copy import deepcopy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.discovery.search_profiles import get_search_profile, save_search_profile
from services.documents.errors import PreparationError
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from workers.tasks import execute_operation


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

    def save_campaign(self, campaign_id="campaign-document-policy", *, profile_id="fixture",
                      mode="USER_REQUESTED_REVIEWED_DRAFTS", company_limit=1):
        save_search_profile(self.store, {
            "id": campaign_id, "profile_id": profile_id,
            "name": "Document policy campaign", "enabled": True,
            "include_titles": ["Systems Engineer"], "source_ids": [],
            "campaign_configuration": {
                "document_policy": {"mode": mode},
                "limits": {"company": company_limit},
            },
        })
        return get_search_profile(self.store, campaign_id)

    def operation_params(self, operation_id):
        with self.store.engine.connect() as connection:
            return connection.execute(select(m.operations.c.params).where(
                m.operations.c.id == operation_id,
            )).scalar_one()

    def execute(self, operation_id):
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        }
        with patch.dict(os.environ, environment):
            return execute_operation(operation_id)

    def test_prepare_request_pins_campaign_version_and_rejects_stale_edit_before_documents(self):
        with fixture_server() as origin, TestClient(create_app(
                self.store, origin, self.root, operation_mode="FIXTURE")) as client:
            discover(self.store, origin, "fixture")
            job = self.store.jobs("fixture")[0]
            campaign = self.save_campaign()
            version = campaign["criteria"]["campaign_configuration"]["configuration_version"]
            response = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_id": "campaign-document-policy",
            })
            self.assertEqual(response.status_code, 202, response.text)
            operation_id = response.json()["operation_id"]
            params = self.operation_params(operation_id)
            self.assertEqual(params["campaign_id"], "campaign-document-policy")
            self.assertEqual(params["campaign_configuration_version"], version)

            self.save_campaign(company_limit=2)
            result = self.execute(operation_id)

        self.assertEqual(result["status"], "DEAD_LETTERED", result)
        self.assertEqual(result["error_category"], "APPLICATION_CAMPAIGN_POLICY_CHANGED")
        with self.store.engine.connect() as connection:
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one()
            prepared = connection.execute(select(m.audit.c.id).where(
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).all()
        self.assertEqual(operation["state"], "DEAD_LETTERED")
        self.assertEqual(operation["error"], "APPLICATION_CAMPAIGN_POLICY_CHANGED")
        self.assertEqual(prepared, [])
        self.assertEqual(self.store.count("applications"), 0)

    def test_prepare_request_rejects_missing_foreign_stale_or_disabled_campaign_policy(self):
        with fixture_server() as origin, TestClient(create_app(
                self.store, origin, self.root, operation_mode="FIXTURE")) as client:
            discover(self.store, origin, "fixture")
            job = self.store.jobs("fixture")[0]
            campaign = self.save_campaign()
            version = campaign["criteria"]["campaign_configuration"]["configuration_version"]
            other = deepcopy(PROFILE)
            other.update(id="other-profile", email="other@example.test", answers=[])
            self.store.save_profile(other)
            self.save_campaign("foreign-campaign", profile_id="other-profile")

            missing = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_id": "missing-campaign",
            })
            self.assertEqual(missing.status_code, 409, missing.text)
            self.assertEqual(missing.json()["detail"]["code"],
                             "APPLICATION_CAMPAIGN_POLICY_UNAVAILABLE")

            foreign = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_id": "foreign-campaign",
            })
            self.assertEqual(foreign.status_code, 409, foreign.text)
            self.assertEqual(foreign.json()["detail"]["code"],
                             "APPLICATION_CAMPAIGN_POLICY_UNAVAILABLE")

            version_without_campaign = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_configuration_version": version,
            })
            self.assertEqual(version_without_campaign.status_code, 422)

            stale = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_id": "campaign-document-policy",
                "campaign_configuration_version": "sha256:" + "0" * 64,
            })
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(stale.json()["detail"]["code"],
                             "APPLICATION_CAMPAIGN_POLICY_CHANGED")

            accepted = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_id": "campaign-document-policy",
                "campaign_configuration_version": version,
            })
            self.assertEqual(accepted.status_code, 202, accepted.text)
            params = self.operation_params(accepted.json()["operation_id"])
            self.assertEqual(params["campaign_configuration_version"], version)

            save_search_profile(self.store, {
                "id": "campaign-document-policy", "profile_id": "fixture",
                "name": "Document policy campaign", "enabled": False,
            })
            disabled = client.post("/applications", json={
                "profile_id": "fixture", "job_id": job["id"],
                "campaign_id": "campaign-document-policy",
            })
            self.assertEqual(disabled.status_code, 409, disabled.text)
            self.assertEqual(disabled.json()["detail"]["code"],
                             "APPLICATION_CAMPAIGN_POLICY_UNAVAILABLE")

    def test_campaign_linked_reprepare_is_idempotent_and_rejects_changed_policy(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        jobs = self.store.jobs("fixture")
        self.assertTrue(jobs)
        campaign = self.save_campaign(mode="APPROVED_PROFILE_ONLY")
        old_version = campaign["criteria"]["campaign_configuration"]["configuration_version"]
        application_id = prepare(
            self.store, jobs[0]["id"], "fixture", self.root,
            campaign_id="campaign-document-policy",
        )
        application = self.store.application(application_id)
        self.assertEqual(application["document_version"], 1)
        with self.store.engine.connect() as connection:
            first_receipt_count = len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).all())

        repeated_id = prepare(
            self.store, jobs[0]["id"], "fixture", self.root,
            campaign_id="campaign-document-policy",
        )
        self.assertEqual(repeated_id, application_id)
        self.assertEqual(self.store.application(application_id)["document_version"], 1)
        with self.store.engine.connect() as connection:
            repeated_receipt_count = len(connection.execute(select(m.audit.c.id).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            )).all())
        self.assertEqual(repeated_receipt_count, first_receipt_count)

        app = create_app(
            self.store, "http://127.0.0.1:1", self.root,
            operation_mode="FIXTURE",
        )
        with TestClient(app) as client:
            profile = self.store.profile("fixture")
            payload = {
                "expected_document_version": 1,
                "expected_application_profile_version": application["profile_version"],
                "expected_profile_version": profile["version"],
                "expected_state": "PREPARED",
            }
            unchanged = client.post(
                f"/profiles/fixture/applications/{application_id}/reprepare",
                json=payload,
            )
            self.assertEqual(unchanged.status_code, 200, unchanged.text)
            self.assertEqual(unchanged.json()["document_version"], 1)

            self.save_campaign(mode="APPROVED_PROFILE_ONLY", company_limit=2)
            changed_version = get_search_profile(
                self.store, "campaign-document-policy",
            )["criteria"]["campaign_configuration"]["configuration_version"]
            self.assertNotEqual(changed_version, old_version)
            stale = client.post(
                f"/profiles/fixture/applications/{application_id}/reprepare",
                json=payload,
            )
            self.assertEqual(stale.status_code, 422, stale.text)
            self.assertEqual(stale.json()["detail"]["code"],
                             "APPLICATION_CAMPAIGN_POLICY_CHANGED")

        with self.assertRaises(PreparationError) as caught:
            prepare(
                self.store, jobs[0]["id"], "fixture", self.root,
                campaign_id="campaign-document-policy",
                campaign_configuration_version=old_version,
                reprepare_expected={
                    "application_id": application_id,
                    "document_version": 1,
                    "application_profile_version": application["profile_version"],
                    "profile_version": self.store.profile("fixture")["version"],
                    "state": "PREPARED",
                },
            )
        self.assertEqual(caught.exception.code, "APPLICATION_CAMPAIGN_POLICY_CHANGED")
        self.assertEqual(self.store.application(application_id)["document_version"], 1)


if __name__ == "__main__":
    unittest.main()
