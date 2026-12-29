"""MJ-REQ-148 distinct channel evidence, policy and planning unit contracts."""
import unittest

from pydantic import ValidationError

from packages.domain.profile import JobPreferences
from packages.persistence.store import identity
from services.dedupe.routes import (
    application_channel_id, distinct_proven_channels, plan_preparation_application,
    route_channel_proof, same_application_channel,
)


class DistinctApplicationChannelUnitTests(unittest.TestCase):
    def _greenhouse(self, tenant="acme", requisition="424242",
                    url="https://job-boards.greenhouse.io/acme/jobs/424242"):
        return {
            "id": "route-gh", "job_id": "job", "company_id": "company",
            "provider": "greenhouse", "tenant": tenant,
            "requisition": requisition, "url": url,
            "authority": "VERIFIED_ATS",
        }

    def _lever(self, requisition="123e4567-e89b-12d3-a456-426614174000"):
        return {
            "id": "route-lever", "job_id": "job", "company_id": "company",
            "provider": "lever", "tenant": "global:acme",
            "requisition": requisition,
            "url": "https://jobs.lever.co/acme/" + requisition.upper() + "/apply",
            "authority": "VERIFIED_ATS",
        }

    def test_preference_defaults_single_and_rejects_unknown_channel_policy(self):
        self.assertEqual(JobPreferences().application_channel_policy, "SINGLE_APPLICATION")
        self.assertEqual(JobPreferences.model_validate({
            "application_channel_policy": "SEPARATE_APPLICATIONS",
        }).application_channel_policy, "SEPARATE_APPLICATIONS")
        with self.assertRaises(ValidationError):
            JobPreferences.model_validate({"application_channel_policy": "ALWAYS_SEPARATE"})

    def test_verified_ats_identity_proves_distinct_systems_and_aliases(self):
        first = self._greenhouse()
        alias = self._greenhouse(
            url="https://boards.greenhouse.io/Acme/jobs/424242?utm_source=board",
        )
        other_tenant = self._greenhouse(tenant="acme-eu",
                                        url="https://boards.greenhouse.io/acme-eu/jobs/424242")
        other_requisition = self._greenhouse(
            requisition="999999",
            url="https://boards.greenhouse.io/acme/jobs/999999",
        )
        lever = self._lever()
        self.assertEqual(route_channel_proof(first), route_channel_proof(alias))
        self.assertNotEqual(route_channel_proof(first), route_channel_proof(other_tenant))
        self.assertNotEqual(route_channel_proof(first), route_channel_proof(other_requisition))
        self.assertNotEqual(route_channel_proof(first), route_channel_proof(lever))
        self.assertTrue(same_application_channel(first, alias))
        self.assertFalse(same_application_channel(first, other_tenant))
        self.assertFalse(same_application_channel(first, other_requisition))
        self.assertTrue(distinct_proven_channels(first, other_tenant))
        self.assertTrue(distinct_proven_channels(first, lever))
        self.assertFalse(distinct_proven_channels(first, alias))

    def test_unproven_routes_never_establish_distinct_channels(self):
        aggregator = {
            "id": "agg", "job_id": "job", "company_id": "company",
            "provider": "job-board", "tenant": "board", "requisition": "424242",
            "url": "https://redirect.example/apply/a", "authority": "AGGREGATOR",
        }
        unknown = {
            "id": "unknown", "job_id": "job", "company_id": "company",
            "provider": "job-board", "tenant": "board", "requisition": "OTHER-1",
            "url": "https://redirect.example/apply/b", "authority": "UNKNOWN",
        }
        board = {
            "id": "board", "job_id": "job", "company_id": "company",
            "provider": "remotive", "tenant": "remotive", "requisition": "424242",
            "url": "https://remotive.example/jobs/1",
            "authority": "TRUSTED_INTEGRATED_BOARD",
        }
        for route in (aggregator, unknown, board):
            self.assertIsNone(route_channel_proof(route))
        self.assertFalse(distinct_proven_channels(aggregator, unknown))
        self.assertFalse(distinct_proven_channels(self._greenhouse(), aggregator))
        self.assertTrue(same_application_channel(self._greenhouse(), aggregator))
        self.assertFalse(same_application_channel(self._greenhouse(), unknown))

    def test_verified_employer_channel_uses_canonical_url_and_requires_evidence(self):
        first = {
            "id": "employer-a", "job_id": "job", "company_id": "company",
            "provider": "employer", "tenant": "", "requisition": "424242",
            "url": "https://careers.acme.test/jobs/424242?utm_source=feed",
            "authority": "VERIFIED_EMPLOYER",
        }
        alias = {**first, "id": "employer-alias",
                 "url": "https://careers.acme.test/jobs/424242?utm_campaign=other"}
        other = {**first, "id": "employer-other",
                 "url": "https://careers.acme.test/jobs/555555"}
        unproven = {**first, "authority": "UNKNOWN"}
        self.assertEqual(route_channel_proof(first), route_channel_proof(alias))
        self.assertNotEqual(route_channel_proof(first), route_channel_proof(other))
        self.assertIsNone(route_channel_proof(unproven))
        self.assertTrue(distinct_proven_channels(first, other))

    def test_mock_ats_verified_tenant_uses_clean_route_fields_but_rejects_opaque_requisition(self):
        route = {
            "id": "mock-a", "job_id": "job", "company_id": "company",
            "provider": "mock-ats", "tenant": "example", "requisition": "CH-1",
            "url": "http://127.0.0.1:18741/apply/CH-1", "authority": "VERIFIED_ATS",
        }
        other = {**route, "id": "mock-b", "requisition": "CH-2",
                 "url": "http://127.0.0.1:18741/apply/CH-2"}
        opaque = {**route, "id": "mock-opaque", "requisition": "redirect-" + "a" * 48,
                  "url": "http://127.0.0.1:18741/apply/opaque"}
        self.assertIsNotNone(route_channel_proof(route))
        self.assertTrue(distinct_proven_channels(route, other))
        self.assertIsNone(route_channel_proof(opaque))
        self.assertFalse(same_application_channel(route, opaque))

    def test_planning_requires_opt_in_and_proven_distinct_evidence(self):
        greenhouse = self._greenhouse()
        lever = self._lever()
        unproven = {
            "id": "unproven", "job_id": "job", "company_id": "company",
            "provider": "job-board", "tenant": "board", "requisition": "OTHER-1",
            "url": "https://redirect.example/apply/x", "authority": "AGGREGATOR",
        }
        routes = {route["id"]: route for route in (greenhouse, lever, unproven)}
        legacy_id = identity("job", "profile")
        first = plan_preparation_application(
            "job", "profile", greenhouse, [], routes, "SEPARATE_APPLICATIONS",
        )
        self.assertEqual(first["application_id"], legacy_id)
        self.assertEqual(first["mode"], "NEW_PRIMARY")
        existing = [{
            "id": legacy_id, "job_id": "job", "profile_id": "profile",
            "route_id": greenhouse["id"], "created_at": "2026-01-01T00:00:00Z",
        }]
        same = plan_preparation_application(
            "job", "profile", greenhouse, existing, routes, "SEPARATE_APPLICATIONS",
        )
        self.assertEqual(same["application_id"], legacy_id)
        self.assertEqual(same["mode"], "SAME_CHANNEL")
        separate = plan_preparation_application(
            "job", "profile", lever, existing, routes, "SEPARATE_APPLICATIONS",
        )
        self.assertEqual(
            separate["application_id"],
            identity("application-channel", "job", "profile", route_channel_proof(lever)),
        )
        self.assertEqual(separate["mode"], "NEW_SEPARATE_CHANNEL")
        with self.assertRaisesRegex(ValueError, "APPLICATION_CHANNEL_EVIDENCE_REQUIRED"):
            plan_preparation_application(
                "job", "profile", unproven, existing, routes, "SEPARATE_APPLICATIONS",
            )
        default_policy = plan_preparation_application(
            "job", "profile", lever, existing, routes, "SINGLE_APPLICATION",
        )
        self.assertEqual(default_policy["application_id"], legacy_id)
        self.assertEqual(default_policy["mode"], "SAME_APPLICATION_ROUTE_CHANGE")
        with self.assertRaisesRegex(ValueError, "APPLICATION_CHANNEL_EVIDENCE_REQUIRED"):
            application_channel_id("job", "profile", unproven)


if __name__ == "__main__":
    unittest.main()
