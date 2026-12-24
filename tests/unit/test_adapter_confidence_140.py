"""MJ-REQ-140 adapter confidence: fixed fixture-tested score, fail closed."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import unittest

from packages.domain.safety import Policy, SubmissionContext, evaluate_submission
from services.applications.adapter_confidence import (
    CAPABILITY_WEIGHTS,
    FIXTURE_CAPABILITY_RECORDS,
    PARTIAL_CONFIDENCE_CAP,
    REASON_CAPABILITY_UNKNOWN,
    REASON_EVIDENCE_INVALID,
    REASON_RECORD_INVALID,
    REASON_RECORD_PARTIAL,
    REASON_RECORD_STALE,
    REASON_RECORD_UNKNOWN,
    REASON_VERIFIED,
    STATUS_PARTIAL,
    STATUS_STALE,
    STATUS_UNKNOWN,
    STATUS_VERIFIED,
    FixtureCapabilityRecord,
    adapter_contract_revision,
    derive_adapter_confidence,
    explain_adapter_confidence,
)
from services.applications.adapters.ashby import AshbyApplicationAdapter
from services.applications.adapters.generic_html import GenericHTMLApplicationAdapter
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.adapters.lever import LeverApplicationAdapter
from services.applications.auto_submit_rule import (
    MINIMUM_APPLICATION_ADAPTER_CONFIDENCE,
    evaluate_auto_submit_rule,
)
from services.applications.rule_engine import RULE_FAILED

REPO_ROOT = Path(__file__).resolve().parents[2]
ADAPTERS = (
    (GreenhouseApplicationAdapter, "greenhouse"),
    (LeverApplicationAdapter, "lever"),
    (AshbyApplicationAdapter, "ashby"),
)
GOOD_RULE_FACTS = {
    "match_score": 92,
    "application_adapter_confidence": 96,
    "required_questions_resolved": True,
    "sensitive_review_required": False,
    "captcha": False,
    "duplicate_application": False,
    "source_autosubmit_enabled": True,
}


def context_with_confidence(confidence: int) -> SubmissionContext:
    return SubmissionContext(
        target="MOCK",
        state="READY_TO_SUBMIT",
        match_score=80,
        confidence=confidence,
        quality_approved=True,
        facts_verified=True,
        source_allowed=True,
        sensitive_answers_approved=True,
    )


def fresh_record(provider: str, adapter) -> FixtureCapabilityRecord:
    base = FIXTURE_CAPABILITY_RECORDS[provider]
    return replace(
        base,
        adapter_revision=adapter_contract_revision(adapter),
    )


class AdapterConfidenceTests(unittest.TestCase):
    def test_review_first_adapters_have_a_fixed_verified_80_score(self):
        expected_true = {
            "route_normalization", "form_metadata_extraction",
            "human_review_for_uncertainty", "mock_fixture_upload",
        }
        expected_false = {
            "document_upload", "live_form_interaction", "submission",
        }
        for adapter_type, provider in ADAPTERS:
            adapter = adapter_type()
            with self.subTest(provider=provider):
                result = derive_adapter_confidence(adapter)
                self.assertEqual(result.provider, provider)
                self.assertEqual(result.status, STATUS_VERIFIED)
                self.assertEqual(result.score, 80)
                self.assertEqual(result.reasons, (REASON_VERIFIED,))
                self.assertEqual(set(result.verified_capabilities), expected_true)
                self.assertEqual(set(result.unsupported_capabilities), expected_false)
                self.assertEqual(result.untested_capabilities, ())
                self.assertEqual(result.unearned_capabilities, ())
                self.assertEqual(
                    sum(CAPABILITY_WEIGHTS[name]
                        for name in result.verified_capabilities),
                    80,
                )
                self.assertEqual(dict(result.earned_points), {
                    "route_normalization": 10,
                    "form_metadata_extraction": 20,
                    "human_review_for_uncertainty": 20,
                    "mock_fixture_upload": 30,
                })
                self.assertEqual(
                    result.adapter_revision,
                    adapter_contract_revision(adapter),
                )
                self.assertEqual(
                    result.adapter_revision,
                    FIXTURE_CAPABILITY_RECORDS[provider].adapter_revision,
                )

    def test_explanation_lists_rubric_and_derivation(self):
        explanation = explain_adapter_confidence(GreenhouseApplicationAdapter())
        self.assertEqual(explanation["score"], 80)
        self.assertEqual(explanation["status"], STATUS_VERIFIED)
        self.assertEqual(explanation["rubric_weights"], dict(CAPABILITY_WEIGHTS))
        self.assertEqual(sum(explanation["rubric_weights"].values()), 100)
        self.assertEqual(explanation["partial_score_cap"],
                         PARTIAL_CONFIDENCE_CAP)
        self.assertEqual(explanation["verified_capabilities"], [
            "form_metadata_extraction", "human_review_for_uncertainty",
            "mock_fixture_upload", "route_normalization",
        ])
        self.assertEqual(explanation["unsupported_capabilities"], [
            "document_upload", "live_form_interaction", "submission",
        ])
        self.assertEqual(explanation["reasons"], [REASON_VERIFIED])

    def test_every_record_cites_existing_fixture_test_files(self):
        for provider, record in FIXTURE_CAPABILITY_RECORDS.items():
            with self.subTest(provider=provider):
                self.assertIsInstance(record, FixtureCapabilityRecord)
                self.assertEqual(record.provider, provider)
                self.assertEqual(
                    set(record.declared_capabilities),
                    set(CAPABILITY_WEIGHTS),
                )
                self.assertEqual(
                    set(record.fixture_tests),
                    set(CAPABILITY_WEIGHTS),
                )
                self.assertTrue(all(
                    type(value) is bool
                    for value in record.declared_capabilities.values()))
                for capability, references in record.fixture_tests.items():
                    with self.subTest(provider=provider, capability=capability):
                        self.assertIsInstance(references, tuple)
                        self.assertTrue(references)
                        for reference in references:
                            path = REPO_ROOT / reference
                            self.assertTrue(path.is_file(), reference)
                            self.assertEqual(path.suffix, ".py")

    def test_unknown_record_and_unknown_provider_fail_closed(self):
        adapter = GreenhouseApplicationAdapter()
        result = derive_adapter_confidence(adapter, records={})
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)
        self.assertIn(REASON_RECORD_UNKNOWN, result.reasons)
        self.assertFalse(derive_adapter_confidence(adapter, records={}).score)

        class UnknownAdapter:
            provider = "teleporter"

            def capabilities(self):
                return {
                    "route_normalization": True,
                    "form_metadata_extraction": True,
                    "human_review_for_uncertainty": True,
                    "mock_fixture_upload": True,
                    "document_upload": False,
                    "live_form_interaction": False,
                    "submission": False,
                }

        unknown = derive_adapter_confidence(UnknownAdapter())
        self.assertEqual(unknown.status, STATUS_UNKNOWN)
        self.assertEqual(unknown.score, 0)
        self.assertIn(REASON_RECORD_UNKNOWN, unknown.reasons)

    def test_unknown_capability_vocabulary_fails_closed(self):
        # A different/unknown capability key is not silently ignored.
        generic = GenericHTMLApplicationAdapter()
        result = derive_adapter_confidence(generic)
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)
        self.assertIn(REASON_CAPABILITY_UNKNOWN, result.reasons)

        class ExtendedAdapter:
            provider = "greenhouse"

            def capabilities(self):
                return {
                    "route_normalization": True,
                    "form_metadata_extraction": True,
                    "human_review_for_uncertainty": True,
                    "mock_fixture_upload": True,
                    "document_upload": False,
                    "live_form_interaction": False,
                    "submission": False,
                    "teleportation": True,
                }

        extended = derive_adapter_confidence(ExtendedAdapter())
        self.assertEqual(extended.status, STATUS_UNKNOWN)
        self.assertEqual(extended.score, 0)
        self.assertIn(REASON_CAPABILITY_UNKNOWN, extended.reasons)

    def test_malformed_declarations_fail_closed(self):
        cases = (
            {"route_normalization": True},
            {"route_normalization": "yes", "form_metadata_extraction": True,
             "human_review_for_uncertainty": True, "mock_fixture_upload": True,
             "document_upload": False, "live_form_interaction": False,
             "submission": False},
            {"route_normalization": True, "form_metadata_extraction": True,
             "human_review_for_uncertainty": True, "mock_fixture_upload": True,
             "document_upload": False, "live_form_interaction": False,
             "submission": 0},
            None,
        )
        for declaration in cases:
            with self.subTest(declaration=declaration):
                class BrokenAdapter:
                    provider = "greenhouse"

                    def capabilities(self, value=declaration):
                        return value

                result = derive_adapter_confidence(BrokenAdapter())
                self.assertEqual(result.status, STATUS_UNKNOWN)
                self.assertEqual(result.score, 0)

        class RaisesAdapter:
            provider = "greenhouse"

            def capabilities(self):
                raise RuntimeError("unavailable")

        raised = derive_adapter_confidence(RaisesAdapter())
        self.assertEqual(raised.status, STATUS_UNKNOWN)
        self.assertEqual(raised.score, 0)

    def test_stale_revision_declaration_and_provider_records_fail_closed(self):
        adapter = GreenhouseApplicationAdapter()
        base = FIXTURE_CAPABILITY_RECORDS["greenhouse"]
        stale_revision = replace(base, adapter_revision="0" * 64)
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": stale_revision})
        self.assertEqual(result.status, STATUS_STALE)
        self.assertEqual(result.score, 0)
        self.assertEqual(result.reasons, (REASON_RECORD_STALE,))

        stale_declaration = replace(
            base,
            declared_capabilities={
                **dict(base.declared_capabilities), "submission": True},
        )
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": stale_declaration})
        self.assertEqual(result.status, STATUS_STALE)
        self.assertEqual(result.score, 0)

        wrong_provider = replace(base, provider="lever")
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": wrong_provider})
        self.assertEqual(result.status, STATUS_STALE)
        self.assertEqual(result.score, 0)

        class ChangedCapabilitiesAdapter:
            provider = "greenhouse"

            def capabilities(self):
                return {**GreenhouseApplicationAdapter().capabilities(),
                        "submission": True}

        changed = derive_adapter_confidence(
            ChangedCapabilitiesAdapter(),
            records={"greenhouse": fresh_record("greenhouse", adapter)},
        )
        self.assertEqual(changed.status, STATUS_STALE)
        self.assertEqual(changed.score, 0)

    def test_partial_capability_records_fail_below_admission_threshold(self):
        adapter = GreenhouseApplicationAdapter()
        base = FIXTURE_CAPABILITY_RECORDS["greenhouse"]

        missing_true = replace(
            base,
            fixture_tests={
                key: value for key, value in base.fixture_tests.items()
                if key != "mock_fixture_upload"
            },
        )
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": missing_true})
        self.assertEqual(result.status, STATUS_PARTIAL)
        self.assertEqual(result.reasons, (REASON_RECORD_PARTIAL,))
        self.assertEqual(result.score, 50)
        self.assertIn("mock_fixture_upload", result.untested_capabilities)
        self.assertIn("mock_fixture_upload", result.unearned_capabilities)
        self.assertLess(result.score, 80)
        self.assertFalse(evaluate_submission(
            context_with_confidence(result.score), Policy()).allowed)

        missing_false = replace(
            base,
            fixture_tests={
                key: value for key, value in base.fixture_tests.items()
                if key != "document_upload"
            },
        )
        # Even when only a known-unsupported capability lacks its fixture
        # reference, the record is partial and caps below the default gate.
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": missing_false})
        self.assertEqual(result.status, STATUS_PARTIAL)
        self.assertEqual(result.score, PARTIAL_CONFIDENCE_CAP)
        self.assertLess(result.score, 80)
        self.assertIn("document_upload", result.untested_capabilities)
        self.assertFalse(evaluate_submission(
            context_with_confidence(result.score), Policy()).allowed)

        empty_evidence = replace(
            base,
            fixture_tests={
                **dict(base.fixture_tests), "route_normalization": ()},
        )
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": empty_evidence})
        self.assertEqual(result.status, STATUS_PARTIAL)
        self.assertEqual(result.score, 70)
        self.assertIn("route_normalization", result.untested_capabilities)

    def test_malformed_or_unknown_record_fields_fail_closed(self):
        adapter = GreenhouseApplicationAdapter()
        base = FIXTURE_CAPABILITY_RECORDS["greenhouse"]

        bad_evidence = replace(
            base,
            fixture_tests={**dict(base.fixture_tests),
                           "route_normalization": "tests/unit/string.py"},
        )
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": bad_evidence})
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)
        self.assertIn(REASON_EVIDENCE_INVALID, result.reasons)

        extra_key = replace(
            base,
            fixture_tests={
                **dict(base.fixture_tests),
                "teleportation": ("tests/unit/test_adapter_confidence_140.py",),
            },
        )
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": extra_key})
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)

        result = derive_adapter_confidence(
            adapter, records={"greenhouse": "not-a-record"})
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)
        self.assertIn(REASON_RECORD_INVALID, result.reasons)

        non_mapping = replace(base, fixture_tests=())
        result = derive_adapter_confidence(
            adapter, records={"greenhouse": non_mapping})
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)

    def test_wrapper_uses_bound_implementation_and_rejects_provider_mismatch(self):
        class Wrapper:
            def __init__(self, implementation, provider):
                self.implementation = implementation
                self.provider = provider

            def capabilities(self):
                return self.implementation.capabilities()

        wrapped = Wrapper(GreenhouseApplicationAdapter(), "greenhouse")
        result = derive_adapter_confidence(wrapped)
        self.assertEqual(result.status, STATUS_VERIFIED)
        self.assertEqual(result.score, 80)
        mismatched = Wrapper(GreenhouseApplicationAdapter(), "lever")
        result = derive_adapter_confidence(mismatched)
        self.assertEqual(result.status, STATUS_UNKNOWN)
        self.assertEqual(result.score, 0)

    def test_verified_score_feeds_both_existing_confidence_gates(self):
        score = derive_adapter_confidence(GreenhouseApplicationAdapter()).score
        self.assertEqual(score, 80)

        # Existing submission-admission policy gate: equality at default 80
        # admits the reviewed fixture flow, while the auto-submit threshold 96
        # refuses because no adapter is tested for live interaction or submit.
        default_policy = Policy()
        self.assertEqual(default_policy.minimum_confidence, 80)
        self.assertTrue(evaluate_submission(
            context_with_confidence(score), default_policy).allowed)
        strict = Policy(minimum_confidence=96)
        denied = evaluate_submission(context_with_confidence(score), strict)
        self.assertFalse(denied.allowed)
        self.assertIn("CONFIDENCE_BELOW_THRESHOLD", denied.reasons)

        self.assertEqual(MINIMUM_APPLICATION_ADAPTER_CONFIDENCE, 96)
        decision = evaluate_auto_submit_rule({
            **GOOD_RULE_FACTS,
            "application_adapter_confidence": score,
        })
        self.assertFalse(decision.allowed)
        failed = {outcome.rule_id: outcome.reason
                  for outcome in decision.failed}
        self.assertEqual(
            failed, {"application_adapter_confidence": RULE_FAILED})

        unknown = derive_adapter_confidence(
            GreenhouseApplicationAdapter(), records={})
        unknown_denied = evaluate_submission(
            context_with_confidence(unknown.score), default_policy)
        self.assertFalse(unknown_denied.allowed)
        self.assertIn("CONFIDENCE_BELOW_THRESHOLD", unknown_denied.reasons)
        self.assertFalse(evaluate_auto_submit_rule({
            **GOOD_RULE_FACTS,
            "application_adapter_confidence": unknown.score,
        }).allowed)

    def test_derivation_is_deterministic_and_does_not_mutate_registry(self):
        adapter = GreenhouseApplicationAdapter()
        snapshot = {
            provider: (
                dict(record.declared_capabilities),
                dict(record.fixture_tests),
                record.adapter_revision,
            )
            for provider, record in FIXTURE_CAPABILITY_RECORDS.items()
        }
        first = derive_adapter_confidence(adapter)
        second = derive_adapter_confidence(adapter)
        self.assertEqual(first, second)
        self.assertEqual(first.as_dict(), second.as_dict())
        self.assertEqual(snapshot, {
            provider: (
                dict(record.declared_capabilities),
                dict(record.fixture_tests),
                record.adapter_revision,
            )
            for provider, record in FIXTURE_CAPABILITY_RECORDS.items()
        })


if __name__ == "__main__":
    unittest.main()
