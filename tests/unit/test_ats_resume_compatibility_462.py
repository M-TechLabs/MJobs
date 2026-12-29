"""Synthetic fail-closed contracts for MJ-REF-051."""
from copy import deepcopy
import hashlib
import subprocess
import unittest
from unittest.mock import patch

from services.documents.ats_resume_compatibility import (
    MAX_DOCUMENT_BYTES,
    MAX_PROFILE_RULES,
    evaluate_ats_resume_compatibility,
)


def profile(provider=None, expires_on="2027-12-31"):
    evidence = b"canonical synthetic parser contract\n"
    rules = [
        {"id": "format", "scope": "GENERIC", "evaluator": "LOCAL_FORMAT_SUPPORTED",
         "confidence": 1.0, "explanation": "The local resume parser accepts this file format.",
         "evidence_refs": ["local-parser-contract"]},
        {"id": "text", "scope": "GENERIC", "evaluator": "LOCAL_PARSER_TEXT_AVAILABLE",
         "confidence": 1.0, "explanation": "The local parser reported readable text for these exact bytes.",
         "evidence_refs": ["local-parser-contract"]},
    ]
    if provider:
        rules.append({"id": "vendor-format", "scope": "PROVIDER", "evaluator": "PROVIDER_RULE_UNAVAILABLE",
                      "confidence": 0.0, "explanation": "No verified provider rule is available.",
                      "evidence_refs": ["local-parser-contract"]})
    return {"schema_version": 1, "provider": provider, "version": "1.0.0",
            "effective_from": "2026-01-01", "expires_on": expires_on,
            "evidence": [{"id": "local-parser-contract", "source": "canonical://parser-contract",
                          "sha256": hashlib.sha256(evidence).hexdigest()}],
            "rules": rules}, {"local-parser-contract": evidence}


class RegistryAuthority:
    """Test authority stands in for application-owned canonical profile storage."""

    def __init__(self, record):
        self.record = record

    def resolve_profile(self, profile_id):
        return {"profile_id": profile_id, "profile": self.record[0],
                "evidence_content": self.record[1]}


class AtsResumeCompatibility462Tests(unittest.TestCase):
    def evaluate(self, content=b"Synthetic resume text\n", *, provider=None,
                 expires_on="2027-12-31", **kwargs):
        record = profile(provider, expires_on)
        return evaluate_ats_resume_compatibility(
            content, "txt", profile_id="generic-v1", registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(content).hexdigest(),
            as_of="2026-12-14", **kwargs
        )

    def test_local_parser_observation_is_derived_for_exact_unchanged_bytes(self):
        content = b"Synthetic resume text\n"
        before = bytes(content)
        digest = hashlib.sha256(content).hexdigest()
        result = self.evaluate(content)
        self.assertEqual(result["document_sha256"], digest)
        self.assertEqual(result["input_sha256_after"], digest)
        self.assertEqual(content, before)
        self.assertEqual([item["status"] for item in result["signals"]], ["OBSERVED", "OBSERVED"])
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
        self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
        self.assertIn("MJobs' own parser", result["scoring_explanation"]["basis"])
        self.assertIn(
            "does not predict how any employer or vendor system reads a resume",
            result["scoring_explanation"]["basis"],
        )
        self.assertEqual(result["scoring_explanation"]["eligible_signal_ids"], ["format", "text"])
        self.assertTrue(all(item["evidence_refs"] and item["explanation"] for item in result["signals"]))
        self.assertEqual(result["profile"]["evidence"], [{
            "id": "local-parser-contract",
            "source": "canonical://parser-contract",
            "sha256": hashlib.sha256(b"canonical synthetic parser contract\n").hexdigest(),
        }])

    def test_inverted_profile_date_range_fails_closed_as_invalid(self):
        record = profile()
        record[0]["effective_from"] = "2027-12-31"
        record[0]["expires_on"] = "2026-01-01"
        result = evaluate_ats_resume_compatibility(
            b"Synthetic resume text\n", "txt", profile_id="inverted-v1",
            registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(b"Synthetic resume text\n").hexdigest(),
            as_of="2026-12-14",
        )
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertEqual(result["signals"], [])
        self.assertIsNone(result["scoring_explanation"])
        self.assertNotIn("profile", result)

    def test_plausible_but_mismatched_evidence_hash_is_rejected(self):
        record = profile()
        record[0]["evidence"][0]["sha256"] = hashlib.sha256(b"not canonical content").hexdigest()
        result = evaluate_ats_resume_compatibility(
            b"Synthetic resume text\n", "txt", profile_id="generic-v1",
            registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(b"Synthetic resume text\n").hexdigest(),
            as_of="2026-12-14",
        )
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertEqual(result["signals"], [])

    def test_mixed_observed_not_observed_and_unknown_remains_available(self):
        result = self.evaluate(
            b"\xff\xfe not utf8", provider="greenhouse",
            parser_observation={"status": "READY_FOR_REVIEW", "document_sha256": "0" * 64},
            detected_ats={"status": "MATCH", "provider": "greenhouse", "confidence": 1.0,
                          "evidence": ["HOSTNAME"]},
        )
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual(result["signals"][0]["status"], "OBSERVED")
        self.assertEqual(result["signals"][1]["status"], "NOT_OBSERVED")
        self.assertEqual(result["signals"][1]["reason"], "LOCAL_TEXT_EXTRACTION_NOT_READY")
        self.assertEqual(result["signals"][2]["status"], "UNKNOWN")

    def test_all_unknown_provider_only_profile_is_not_available(self):
        record = profile("greenhouse")
        record[0]["rules"] = [record[0]["rules"][-1]]
        result = evaluate_ats_resume_compatibility(
            b"Synthetic resume text\n", "txt", profile_id="greenhouse-v1",
            registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(b"Synthetic resume text\n").hexdigest(),
            as_of="2026-12-14",
        )
        self.assertEqual(result["signals"], [{
            "id": "vendor-format", "scope": "PROVIDER", "status": "UNKNOWN",
            "reason": "NO_VERIFIED_PROVIDER_APPLICABILITY_OR_RULE",
            "applicability": "UNKNOWN_PROVIDER_APPLICABILITY", "confidence": 0.0,
            "explanation": "No verified provider rule is available.",
            "evidence_refs": ["local-parser-contract"], "applicability_evidence": [],
        }])
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "NO_EVALUABLE_SIGNALS")

    def test_unverified_detector_does_not_establish_provider_scope(self):
        result = self.evaluate(
            provider="greenhouse",
            detected_ats={"status": "MATCH", "provider": "greenhouse", "confidence": 1.0,
                          "evidence": ["HOSTNAME"]},
        )
        vendor_signal = result["signals"][-1]
        self.assertEqual(vendor_signal["status"], "UNKNOWN")
        self.assertEqual(vendor_signal["applicability"], "UNKNOWN_PROVIDER_APPLICABILITY")
        self.assertIsNone(result["provider"])
        self.assertEqual(result["score"], 100)
        self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
        self.assertEqual(result["scoring_explanation"]["excluded_unknown_signal_ids"], ["vendor-format"])
        self.assertEqual(result["scoring_explanation"]["eligible_signal_ids"], ["format", "text"])
        self.assertIn(
            "does not predict how any employer or vendor system reads a resume",
            result["scoring_explanation"]["basis"],
        )

    def test_stale_profile_and_missing_authority_remain_unknown(self):
        stale = self.evaluate(expires_on="2026-12-13")
        missing = evaluate_ats_resume_compatibility(
            b"Synthetic resume text\n", "txt", profile_id="generic-v1",
            registry_authority=None,
            selected_document_sha256=hashlib.sha256(b"Synthetic resume text\n").hexdigest(),
            as_of="2026-12-14",
        )
        self.assertEqual(stale["reason"], "PROFILE_STALE")
        self.assertIn("scoring_explanation", stale)
        self.assertIsNone(stale["scoring_explanation"])
        self.assertEqual(missing["status"], "UNKNOWN")
        self.assertEqual(missing["reason"], "TRUSTED_PROFILE_AUTHORITY_MISSING")
        self.assertIn("scoring_explanation", missing)
        self.assertIsNone(missing["scoring_explanation"])

    def test_empty_profile_configuration_remains_unknown(self):
        record = profile()
        record[0]["rules"] = []
        result = evaluate_ats_resume_compatibility(
            b"Synthetic resume text\n", "txt", profile_id="empty-v1",
            registry_authority=RegistryAuthority(record),
            selected_document_sha256=hashlib.sha256(b"Synthetic resume text\n").hexdigest(),
            as_of="2026-12-14",
        )
        self.assertEqual(result["signals"], [])
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "PROFILE_HAS_NO_RULES")

    def test_oversized_document_rule_set_and_evidence_content_fail_closed(self):
        too_many_rules = profile()
        too_many_rules[0]["rules"] *= (MAX_PROFILE_RULES + 1)
        large_evidence = profile()
        large_evidence[1]["local-parser-contract"] = b"x" * (1024 * 1024 + 1)
        document = b"x" * (MAX_DOCUMENT_BYTES + 1)
        common = {"selected_document_sha256": hashlib.sha256(document).hexdigest(),
                  "as_of": "2026-12-14"}
        oversized_doc = evaluate_ats_resume_compatibility(
            document, "txt", profile_id="generic-v1", registry_authority=RegistryAuthority(profile()), **common
        )
        oversized_rules = evaluate_ats_resume_compatibility(
            b"ok", "txt", profile_id="generic-v1", registry_authority=RegistryAuthority(too_many_rules),
            selected_document_sha256=hashlib.sha256(b"ok").hexdigest(), as_of="2026-12-14",
        )
        oversized_source = evaluate_ats_resume_compatibility(
            b"ok", "txt", profile_id="generic-v1", registry_authority=RegistryAuthority(large_evidence),
            selected_document_sha256=hashlib.sha256(b"ok").hexdigest(), as_of="2026-12-14",
        )
        self.assertEqual(oversized_doc["reason"], "DOCUMENT_SIZE_OUT_OF_BOUNDS")
        self.assertEqual(oversized_rules["reason"], "PROFILE_EVIDENCE_MISMATCH_OR_INVALID")
        self.assertEqual(oversized_source["reason"], "TRUSTED_PROFILE_RECORD_INVALID")

    def test_parser_limit_refusal_is_not_observed_rather_than_ignored(self):
        result = self.evaluate(b"x" * 300_001)
        self.assertEqual(result["signals"][1]["status"], "NOT_OBSERVED")
        self.assertEqual(result["signals"][1]["reason"], "LOCAL_TEXT_EXTRACTION_LIMIT_EXCEEDED")
        self.assertEqual(result["score"], 50)

    def test_unobservable_parser_withholds_score_instead_of_scoring_format_alone(self):
        with patch("services.career_profile.extraction.extract_resume_text",
                   side_effect=RuntimeError("synthetic parser outage")):
            result = self.evaluate()
        self.assertEqual(result["status"], "AVAILABLE")
        self.assertEqual([item["status"] for item in result["signals"]], ["OBSERVED", "UNKNOWN"])
        self.assertIsNone(result["score"])
        self.assertIsNone(result["score_kind"])
        self.assertIsNone(result["score_label"])
        self.assertIsNone(result["scoring_explanation"])

    def test_parser_timeout_or_start_failure_is_unknown_and_withholds_score(self):
        content = b"%PDF- synthetic resume bytes"
        digest = hashlib.sha256(content).hexdigest()
        outcomes = (
            ("timeout", subprocess.TimeoutExpired("parser", 15)),
            ("start_failure", OSError("synthetic launch failure")),
        )
        for label, outcome in outcomes:
            with self.subTest(outcome=label), patch(
                "services.career_profile.extraction._run_parser_process",
                side_effect=outcome,
            ):
                result = evaluate_ats_resume_compatibility(
                    content, "pdf", profile_id="generic-v1",
                    registry_authority=RegistryAuthority(profile()),
                    selected_document_sha256=digest, as_of="2026-12-14",
                )
            self.assertEqual(result["status"], "AVAILABLE")
            self.assertEqual([item["status"] for item in result["signals"]],
                             ["OBSERVED", "UNKNOWN"])
            self.assertEqual(result["signals"][1]["reason"],
                             "LOCAL_PARSER_OBSERVATION_UNKNOWN")
            self.assertEqual(result["document_sha256"], digest)
            self.assertEqual(result["input_sha256_after"], digest)
            self.assertIsNone(result["score"])
            self.assertIsNone(result["score_kind"])
            self.assertIsNone(result["score_label"])
            self.assertIsNone(result["scoring_explanation"])

    def test_no_vendor_specific_score_or_claim_is_emitted(self):
        for vendor in ("greenhouse", "workday", "lever", "ashby", "icims", "oracle_taleo"):
            with self.subTest(vendor=vendor):
                result = self.evaluate(
                    provider=vendor,
                    detected_ats={"status": "MATCH", "provider": vendor, "confidence": 1.0},
                )
                self.assertIsNone(result["provider"])
                self.assertEqual(result["score_kind"], "LOCAL_FORMAT_PARSE_COMPATIBILITY")
                self.assertEqual(result["score_label"], "Compatibility with MJobs' own parser")
                self.assertIn(
                    "does not predict how any employer or vendor system reads a resume",
                    result["scoring_explanation"]["basis"],
                )
                self.assertNotIn(vendor, result["score_label"].lower())
                self.assertNotIn(vendor, result["scoring_explanation"]["basis"].lower())
                for signal in result["signals"]:
                    if signal["scope"] == "PROVIDER":
                        self.assertEqual(signal["status"], "UNKNOWN")
                        self.assertNotIn(
                            signal["id"], result["scoring_explanation"]["eligible_signal_ids"]
                        )

    def test_profile_records_are_not_mutated(self):
        selected = profile()
        before = deepcopy(selected)
        self.evaluate()
        self.assertEqual(selected, before)


if __name__ == "__main__":
    unittest.main()
