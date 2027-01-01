"""Fail-closed conformance for requested-provider/trusted-applicability conflicts (#462)."""
from copy import deepcopy
import hashlib
import unittest

from services.documents.ats_resume_compatibility import evaluate_ats_resume_compatibility
from tests.unit.test_ats_trusted_applicability_462 import (
    ApplicabilityAuthority,
    RegistryAuthority,
    SYNTHETIC_RESUME,
    TRUSTED_RECORD,
    compatibility_profile,
)


class AtsApplicabilityConformance462Tests(unittest.TestCase):
    def evaluate(self, *, provider=None, authority=None, requested_provider=None):
        record = compatibility_profile(provider)
        return evaluate_ats_resume_compatibility(
            SYNTHETIC_RESUME,
            "txt",
            profile_id="profile-v1",
            registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(SYNTHETIC_RESUME).hexdigest(),
            as_of="2026-12-18",
            applicability_authority=authority,
            requested_provider=requested_provider,
        )

    def test_requested_provider_conflict_with_trusted_applicability_fails_closed(self):
        before = deepcopy(TRUSTED_RECORD)
        result = self.evaluate(
            provider=None,
            authority=ApplicabilityAuthority(TRUSTED_RECORD),
            requested_provider="greenhouse",
        )
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["signals"], [])
        self.assertIsNone(result["score"])
        self.assertIsNone(result["score_kind"])
        self.assertIsNone(result["score_label"])
        self.assertIsNone(result["scoring_explanation"])
        self.assertEqual(
            result["document_sha256"],
            hashlib.sha256(SYNTHETIC_RESUME).hexdigest(),
        )
        self.assertEqual(TRUSTED_RECORD, before)

    def test_requested_provider_matching_trusted_applicability_keeps_generic_scope(self):
        result = self.evaluate(
            provider=None,
            authority=ApplicabilityAuthority(TRUSTED_RECORD),
            requested_provider="workday",
        )
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
        self.assertTrue(all(signal["scope"] == "GENERIC" for signal in result["signals"]))

    def test_requested_provider_without_trusted_applicability_stays_local_generic(self):
        result = self.evaluate(
            provider=None,
            authority=None,
            requested_provider="adp_recruiting",
        )
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")


if __name__ == "__main__":
    unittest.main()
