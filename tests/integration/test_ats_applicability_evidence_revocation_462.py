"""Mounted caller must re-evaluate changing tenant evidence on every request."""
import unittest

from sqlalchemy import update

from packages.persistence import models as m
from tests.integration import test_ats_frontend_applicability_contract_462 as fixture


class ApplicabilityEvidenceRevocationTests(unittest.TestCase):
    setUp = fixture.AtsFrontendApplicabilityContract462Tests.setUp
    tearDown = fixture.AtsFrontendApplicabilityContract462Tests.tearDown
    evaluate = fixture.AtsFrontendApplicabilityContract462Tests.evaluate
    snapshot = fixture.AtsFrontendApplicabilityContract462Tests.snapshot

    def test_revocation_and_restoration_are_read_on_each_evaluation(self):
        def check(expected_status, expected_applicability):
            before = self.snapshot()
            response = self.evaluate(
                ats_profile_id="workday-v1", application_id=fixture.APPLICATION_ID
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["provider_applicability"]["status"], expected_status)
            signal = body["signals"][-1]
            self.assertEqual(signal["status"], "UNKNOWN")
            self.assertEqual(signal["applicability"], expected_applicability)
            self.assertNotIn(fixture.TENANT_TEXT, response.text)
            self.assertNotIn("hiring_score", body)
            self.assertEqual(self.snapshot(), before)
            return body

        verified = check("VERIFIED", "UNKNOWN_PROVIDER_RULE")
        self.assertEqual(verified["provider_applicability"]["tenant_sha256"], fixture.TENANT_SHA256)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_ats_tenants).where(
                m.company_ats_tenants.c.id == "fe-acme-workday-tenant-row"
            ).values(evidence=[]))
        revoked = check("UNKNOWN", "UNKNOWN_PROVIDER_APPLICABILITY")
        self.assertIsNone(revoked["provider_applicability"]["tenant_sha256"])
        self.assertEqual(revoked["signals"][-1]["applicability_evidence"], [])
        with self.store.engine.begin() as connection:
            connection.execute(update(m.company_ats_tenants).where(
                m.company_ats_tenants.c.id == "fe-acme-workday-tenant-row"
            ).values(evidence=["SYNTHETIC_PUBLIC_BOARD_EVIDENCE"]))
        restored = check("VERIFIED", "UNKNOWN_PROVIDER_RULE")
        self.assertEqual(restored["provider_applicability"], verified["provider_applicability"])
