"""Synthetic trusted employer/tenant applicability contracts for MJ-REF-051."""
from copy import deepcopy
import hashlib
import unittest

from services.documents.ats_resume_compatibility import (
    TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE,
    evaluate_ats_resume_compatibility,
)


SYNTHETIC_RESUME = b"Synthetic resume text for trusted applicability tests\n"
TENANT_SHA256 = hashlib.sha256(b"synthetic-tenant").hexdigest()
TRUSTED_RECORD = {
    "provider": "workday",
    "basis": TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE,
    "route_id": "synthetic-verified-route",
    "tenant_sha256": TENANT_SHA256,
}


def compatibility_profile(provider=None):
    evidence = b"canonical synthetic parser contract\n"
    rules = [
        {"id": "format", "scope": "GENERIC", "evaluator": "LOCAL_FORMAT_SUPPORTED",
         "confidence": 1.0, "explanation": "The local resume parser accepts this file format.",
         "evidence_refs": ["local-parser-contract"]},
        {"id": "text", "scope": "GENERIC", "evaluator": "LOCAL_PARSER_TEXT_AVAILABLE",
         "confidence": 1.0,
         "explanation": "The local parser reported readable text for these exact bytes.",
         "evidence_refs": ["local-parser-contract"]},
    ]
    if provider is not None:
        rules.append({
            "id": "vendor-rule",
            "scope": "PROVIDER",
            "evaluator": "PROVIDER_RULE_UNAVAILABLE",
            "confidence": 0.0,
            "explanation": "No verified provider rule is available.",
            "evidence_refs": ["local-parser-contract"],
        })
    profile = {
        "schema_version": 1,
        "provider": provider,
        "version": "1.0.0",
        "effective_from": "2026-01-01",
        "expires_on": "2027-12-31",
        "evidence": [{
            "id": "local-parser-contract",
            "source": "canonical://parser-contract",
            "sha256": hashlib.sha256(evidence).hexdigest(),
        }],
        "rules": rules,
    }
    return profile, {"local-parser-contract": evidence}


class RegistryAuthority:
    def __init__(self, record):
        self.record = record

    def resolve_profile(self, profile_id):
        return {
            "profile_id": profile_id,
            "profile": self.record[0],
            "evidence_content": self.record[1],
        }


class ApplicabilityAuthority:
    def __init__(self, record=None, *, raises=False):
        self.record = record
        self.raises = raises

    def resolve_employer_tenant_applicability(self):
        if self.raises:
            raise RuntimeError("synthetic applicability outage")
        return deepcopy(self.record)


class AtsTrustedApplicability462Tests(unittest.TestCase):
    def evaluate(self, *, provider="workday", authority=None, **kwargs):
        record = compatibility_profile(provider)
        return evaluate_ats_resume_compatibility(
            SYNTHETIC_RESUME,
            "txt",
            profile_id="profile-v1",
            registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(SYNTHETIC_RESUME).hexdigest(),
            as_of="2026-12-18",
            applicability_authority=authority,
            **kwargs,
        )

    def test_verified_authority_marks_only_provider_applicability_and_keeps_rules_unknown(self):
        before = deepcopy(TRUSTED_RECORD)
        result = self.evaluate(
            authority=ApplicabilityAuthority(TRUSTED_RECORD),
            detected_ats={"status": "MATCH", "provider": "greenhouse", "confidence": 1.0},
            parser_observation={"status": "READY_FOR_REVIEW"},
        )
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["provider"], "workday")
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
        self.assertEqual([signal["status"] for signal in result["signals"]],
                         ["OBSERVED", "OBSERVED", "UNKNOWN"])
        vendor_signal = result["signals"][-1]
        self.assertEqual(vendor_signal["scope"], "PROVIDER")
        self.assertEqual(vendor_signal["status"], "UNKNOWN")
        self.assertEqual(vendor_signal["applicability"], "UNKNOWN_PROVIDER_RULE")
        self.assertEqual(vendor_signal["reason"], "NO_VERIFIED_PROVIDER_RULE")
        self.assertEqual(vendor_signal["applicability_evidence"], [{
            "basis": TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE,
            "route_id": "synthetic-verified-route",
            "tenant_sha256": TENANT_SHA256,
        }])
        self.assertEqual(
            result["scoring_explanation"]["excluded_unknown_signal_ids"],
            ["vendor-rule"],
        )
        self.assertEqual(TRUSTED_RECORD, before)
        self.assertEqual(result["document_sha256"], hashlib.sha256(SYNTHETIC_RESUME).hexdigest())
        self.assertEqual(result["input_sha256_after"], result["document_sha256"])

    def test_unverified_authority_leaves_provider_and_rules_unknown(self):
        for authority in (
            None,
            ApplicabilityAuthority(None),
        ):
            with self.subTest(authority=authority):
                result = self.evaluate(authority=authority)
                self.assertIsNone(result["provider"])
                vendor_signal = result["signals"][-1]
                self.assertEqual(vendor_signal["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY")
                self.assertEqual(
                    vendor_signal["reason"],
                    "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
                )
                self.assertEqual(vendor_signal["applicability_evidence"], [])
                self.assertEqual(result["score"], 100)

    def test_missing_or_failing_authority_fails_closed_unknown(self):
        missing = self.evaluate(authority=object())
        self.assertEqual(missing["status"], "UNKNOWN")
        self.assertEqual(missing["reason"], "TRUSTED_APPLICABILITY_AUTHORITY_MISSING")
        self.assertEqual(missing["signals"], [])
        failed = self.evaluate(authority=ApplicabilityAuthority(raises=True))
        self.assertEqual(failed["status"], "UNKNOWN")
        self.assertEqual(failed["reason"], "TRUSTED_APPLICABILITY_UNAVAILABLE")
        self.assertEqual(failed["signals"], [])

    def test_malformed_trusted_record_fails_closed_unknown(self):
        malformed_records = (
            [],
            {**TRUSTED_RECORD, "extra": "unexpected"},
            {**TRUSTED_RECORD, "provider": "unknown-provider"},
            {**TRUSTED_RECORD, "basis": "DETECTED_ATS"},
            {**TRUSTED_RECORD, "route_id": ""},
            {**TRUSTED_RECORD, "route_id": " route "},
            {**TRUSTED_RECORD, "tenant_sha256": "not-a-digest"},
            {key: value for key, value in TRUSTED_RECORD.items() if key != "tenant_sha256"},
        )
        for record in malformed_records:
            with self.subTest(record=record):
                result = self.evaluate(authority=ApplicabilityAuthority(record))
                self.assertEqual(result["status"], "UNKNOWN")
                self.assertEqual(result["reason"], "TRUSTED_APPLICABILITY_RECORD_INVALID")
                self.assertIsNone(result["provider"])
                self.assertEqual(result["signals"], [])
                self.assertIsNone(result["score"])

    def test_provider_mismatch_fails_closed_without_provider_claim(self):
        result = self.evaluate(
            provider="greenhouse",
            authority=ApplicabilityAuthority(TRUSTED_RECORD),
        )
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "TRUSTED_PROVIDER_APPLICABILITY_MISMATCH")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["signals"], [])
        self.assertIsNone(result["score"])
        self.assertIsNone(result["score_kind"])
        self.assertIsNone(result["scoring_explanation"])
        self.assertNotIn("greenhouse", str(result.get("scoring_explanation")))

    def test_generic_profile_does_not_gain_provider_claim_from_trusted_route(self):
        result = self.evaluate(
            provider=None,
            authority=ApplicabilityAuthority(TRUSTED_RECORD),
        )
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertIsNone(result["provider"])
        self.assertEqual([signal["status"] for signal in result["signals"]],
                         ["OBSERVED", "OBSERVED"])
        self.assertTrue(all(
            signal["applicability"] == "APPLICABLE"
            and signal["applicability_evidence"] == []
            for signal in result["signals"]
        ))

    def test_raw_detector_and_parser_hints_never_establish_applicability(self):
        result = self.evaluate(
            provider="workday",
            detected_ats={
                "status": "MATCH",
                "provider": "workday",
                "confidence": 1.0,
                "evidence": ["HOSTNAME"],
            },
            parser_observation={"status": "READY_FOR_REVIEW"},
        )
        self.assertIsNone(result["provider"])
        self.assertEqual(result["signals"][-1]["applicability"],
                         "UNKNOWN_PROVIDER_APPLICABILITY")
        self.assertEqual(result["signals"][-1]["applicability_evidence"], [])


if __name__ == "__main__":
    unittest.main()
