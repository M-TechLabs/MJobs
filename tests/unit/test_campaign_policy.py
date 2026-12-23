"""Campaign policy precedence and profile-scope checks for #459."""
import tempfile
import unittest
from pathlib import Path

from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.campaign_policy import (
    CampaignPolicyError,
    document_policy_for_campaign,
    effective_submission_policy,
    submission_policy_for_application,
)
from services.applications.configuration import configured_submission_policy
from services.discovery.search_profiles import get_search_profile, save_search_profile
from tests.integration.test_spine import PROFILE


class CampaignPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-campaign-policy-")
        self.addCleanup(self.temporary.cleanup)
        self.store = Store(f"sqlite:///{(Path(self.temporary.name) / 'campaign.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.save_profile(dict(PROFILE))
        self.save_campaign()

    def save_campaign(self, *, enabled=True, mode="APPROVED_PROFILE_ONLY", company_limit=2):
        save_search_profile(self.store, {
            "id": "campaign-policy", "profile_id": "fixture", "name": "Policy campaign",
            "enabled": enabled, "source_ids": [],
            "include_titles": ["Systems Engineer"],
            "campaign_configuration": {
                "document_policy": {"mode": mode},
                "limits": {"company": company_limit},
            },
        })
        return get_search_profile(self.store, "campaign-policy")

    def test_document_policy_requires_enabled_campaign_and_matching_profile(self):
        with self.store.engine.connect() as connection:
            policy = document_policy_for_campaign(
                connection, "campaign-policy", "fixture", user_requested=True,
            )
            self.assertEqual(policy["document_policy"]["mode"], "APPROVED_PROFILE_ONLY")
            with self.assertRaises(CampaignPolicyError):
                document_policy_for_campaign(
                    connection, "campaign-policy", "different-profile", user_requested=True,
                )
        self.save_campaign(enabled=False)
        with self.store.engine.connect() as connection, self.assertRaises(CampaignPolicyError):
            document_policy_for_campaign(
                connection, "campaign-policy", "fixture", user_requested=True,
            )

    def test_reviewed_draft_policy_requires_explicit_user_request(self):
        self.save_campaign(mode="USER_REQUESTED_REVIEWED_DRAFTS")
        with self.store.engine.connect() as connection:
            with self.assertRaisesRegex(CampaignPolicyError, "USER_REQUEST_REQUIRED"):
                document_policy_for_campaign(
                    connection, "campaign-policy", "fixture", user_requested=False,
                )
            policy = document_policy_for_campaign(
                connection, "campaign-policy", "fixture", user_requested=True,
            )
        self.assertTrue(policy["document_policy"]["require_user_review"])

    def test_campaign_company_cap_never_raises_global_cap_and_zero_denies(self):
        self.assertFalse(configured_submission_policy({}).external_submissions_enabled)
        global_policy = Policy(external_submissions_enabled=False, company_limit=7)
        self.assertEqual(effective_submission_policy(
            global_policy, {"company": 2},
        ).company_limit, 2)
        self.assertEqual(effective_submission_policy(
            Policy(external_submissions_enabled=False, company_limit=1), {"company": 5},
        ).company_limit, 1)
        self.assertEqual(effective_submission_policy(
            Policy(external_submissions_enabled=False, company_limit=0), {"company": 5},
        ).company_limit, 0)
        self.assertFalse(global_policy.external_submissions_enabled)

    def test_unlinked_application_keeps_global_policy_unchanged(self):
        global_policy = configured_submission_policy({})
        with self.store.engine.connect() as connection:
            effective = submission_policy_for_application(
                connection, {"id": "unlinked-application", "profile_id": "fixture"},
                global_policy,
            )
        self.assertEqual(effective, global_policy)

    def test_submission_policy_uses_preparation_receipt_and_fails_closed_when_changed(self):
        campaign = get_search_profile(self.store, "campaign-policy")
        version = campaign["criteria"]["campaign_configuration"]["configuration_version"]
        with self.store.engine.begin() as connection:
            connection.execute(m.audit.insert().values(
                id="campaign-policy-test-receipt", entity_id="application-policy",
                action="DOCUMENTS_PREPARED", timestamp="2026-12-21T20:00:00+00:00",
                payload={"preparation_config": {
                    "campaign_id": "campaign-policy",
                    "campaign_configuration_version": version,
                }},
            ))
        application = {"id": "application-policy", "profile_id": "fixture"}
        global_policy = Policy(external_submissions_enabled=False, company_limit=5)
        with self.store.engine.connect() as connection:
            effective = submission_policy_for_application(connection, application, global_policy)
        self.assertEqual(effective.company_limit, 2)
        self.assertFalse(effective.external_submissions_enabled)

        self.save_campaign(company_limit=1)
        with self.store.engine.connect() as connection, self.assertRaisesRegex(
                CampaignPolicyError, "POLICY_CHANGED"):
            submission_policy_for_application(connection, application, global_policy)


if __name__ == "__main__":
    unittest.main()
