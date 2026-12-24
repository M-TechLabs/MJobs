"""MJ-REQ-150 auto-submit rule: evaluation-only, fail-closed edges."""
import copy
import unittest

from services.applications.auto_submit_rule import (
    AUTO_SUBMIT_RULE_DENIED,
    AutoSubmitRuleDecision,
    evaluate_auto_submit_rule,
)
from services.applications.rule_engine import (
    RULE_FAILED,
    RULE_FACT_MALFORMED,
    RULE_FACT_UNKNOWN,
    RuleConfigurationError,
)

GOOD = {
    "match_score": 92,
    "application_adapter_confidence": 96,
    "required_questions_resolved": True,
    "sensitive_review_required": False,
    "captcha": False,
    "duplicate_application": False,
    "source_autosubmit_enabled": True,
}


def failed(facts):
    return {o.rule_id: o.reason for o in evaluate_auto_submit_rule(facts).failed}


class AutoSubmitRuleTests(unittest.TestCase):
    def test_issue_example_passes_at_exact_thresholds(self):
        decision = evaluate_auto_submit_rule(GOOD)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.failed, ())
        self.assertEqual(decision.reasons, ())
        self.assertIsInstance(decision, AutoSubmitRuleDecision)

    def test_issue_example_passes_above_thresholds(self):
        self.assertTrue(evaluate_auto_submit_rule({
            **GOOD, "match_score": 100,
            "application_adapter_confidence": 100}).allowed)
        self.assertTrue(evaluate_auto_submit_rule({
            **GOOD, "match_score": 99.5,
            "application_adapter_confidence": 99.999}).allowed)

    def test_each_criterion_can_fail_independently(self):
        cases = {
            "match_score": {"match_score": 91.99},
            "application_adapter_confidence": {
                "application_adapter_confidence": 95.999},
            "required_questions_resolved": {"required_questions_resolved": False},
            "sensitive_review_required": {"sensitive_review_required": True},
            "captcha": {"captcha": True},
            "duplicate_application": {"duplicate_application": True},
            "source_autosubmit_enabled": {"source_autosubmit_enabled": False},
        }
        for field, patch in cases.items():
            with self.subTest(field):
                decision = evaluate_auto_submit_rule({**GOOD, **patch})
                self.assertFalse(decision.allowed)
                self.assertEqual(
                    failed({**GOOD, **patch}), {field: RULE_FAILED})
                self.assertEqual(decision.reasons, (
                    AUTO_SUBMIT_RULE_DENIED,
                    f"AUTO_SUBMIT_RULE_{field}_RULE_FAILED",
                ))

    def test_missing_and_none_facts_fail_closed(self):
        for field in GOOD:
            with self.subTest(field=field):
                missing = dict(GOOD)
                del missing[field]
                self.assertEqual(failed(missing), {field: RULE_FACT_UNKNOWN})
                self.assertEqual(
                    failed({**GOOD, field: None}), {field: RULE_FACT_UNKNOWN})
        self.assertFalse(evaluate_auto_submit_rule({}).allowed)
        self.assertEqual(len(evaluate_auto_submit_rule({}).failed), len(GOOD))

    def test_no_short_circuit_reports_every_failure(self):
        decision = evaluate_auto_submit_rule({
            **GOOD, "match_score": 1, "captcha": True,
            "source_autosubmit_enabled": None})
        self.assertFalse(decision.allowed)
        self.assertEqual(set(failed({
            **GOOD, "match_score": 1, "captcha": True,
            "source_autosubmit_enabled": None})), {
            "match_score", "captcha", "source_autosubmit_enabled"})
        self.assertEqual(len(decision.outcomes), len(GOOD))

    def test_malformed_numeric_facts_fail_closed(self):
        malformed = (
            "92", True, False, [], {}, float("nan"), float("inf"),
            float("-inf"), -1, -0.01, 10 ** 400,
        )
        for field in ("match_score", "application_adapter_confidence"):
            for value in malformed:
                with self.subTest(field=field, value=repr(value)[:30]):
                    self.assertEqual(
                        failed({**GOOD, field: value}),
                        {field: RULE_FACT_MALFORMED})

    def test_out_of_range_numeric_facts_fail_closed(self):
        for value in (100.01, 150):
            with self.subTest(field="match_score", value=value):
                self.assertEqual(
                    failed({**GOOD, "match_score": value}),
                    {"match_score": RULE_FACT_MALFORMED})
        for value in (100.01, 150, -0.0001):
            with self.subTest(field="confidence", value=value):
                self.assertEqual(
                    failed({**GOOD,
                            "application_adapter_confidence": value}),
                    {"application_adapter_confidence": RULE_FACT_MALFORMED})

    def test_adapter_confidence_ratio_values_are_scores_not_acceptance(self):
        # The owner decision maps the spec's 0.96 to 96 on the 0-100 scale.
        # Small ratio-shaped values such as 0.96 are valid scores but far below
        # the threshold, so they fail rather than being treated as 96%.
        for value in (0, 0.96, 1.0):
            with self.subTest(value=value):
                self.assertEqual(
                    failed({**GOOD, "application_adapter_confidence": value}),
                    {"application_adapter_confidence": RULE_FAILED})

    def test_boolean_criteria_are_type_strict(self):
        for field in (
                "required_questions_resolved", "sensitive_review_required",
                "captcha", "duplicate_application",
                "source_autosubmit_enabled"):
            for value in (1, 0, "true", "false", [], {}):
                with self.subTest(field=field, value=repr(value)):
                    self.assertEqual(
                        failed({**GOOD, field: value}),
                        {field: RULE_FACT_MALFORMED})

    def test_non_mapping_facts_are_rejected(self):
        for facts in (None, [], (), "facts", 1):
            with self.subTest(facts=repr(facts)), self.assertRaises(
                    RuleConfigurationError):
                evaluate_auto_submit_rule(facts)

    def test_inputs_not_mutated_and_deterministic(self):
        facts = copy.deepcopy(GOOD)
        first = evaluate_auto_submit_rule(facts)
        second = evaluate_auto_submit_rule(facts)
        self.assertEqual(first, second)
        self.assertEqual(facts, GOOD)

    def test_extra_facts_do_not_affect_decision(self):
        self.assertTrue(evaluate_auto_submit_rule({
            **GOOD, "sensitive_review_required_legacy": True}).allowed)


if __name__ == "__main__":
    unittest.main()
