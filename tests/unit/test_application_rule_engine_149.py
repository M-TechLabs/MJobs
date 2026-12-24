"""MJ-REQ-149 rule engine: the issue's example rule set and fail-closed edges."""
import copy
import unittest

from services.applications import rule_engine as re_
from services.applications.rule_engine import RuleConfigurationError, evaluate_rules

ISSUE_RULES = [
    {"id": "score", "field": "match_score", "op": "gte", "value": 85},
    {"id": "remote", "field": "remote", "op": "is_true"},
    {"id": "salary", "field": "salary", "op": "salary_minimum", "value": 100000,
     "allow_unknown": True},
    {"id": "level", "field": "experience_level", "op": "level_below", "value": "SENIOR"},
    {"id": "blacklist", "field": "blacklisted_company", "op": "is_false"},
    {"id": "clearance", "field": "clearance_required", "op": "is_false"},
]
GOOD = {"match_score": 90, "remote": True, "salary": 120000, "experience_level": "MID",
        "blacklisted_company": False, "clearance_required": False}


def failed(facts, rules=ISSUE_RULES):
    d = evaluate_rules(rules, facts)
    return {o.rule_id: o.reason for o in d.failed}


class RuleEngineTests(unittest.TestCase):
    def test_issue_example_passes(self):
        d = evaluate_rules(ISSUE_RULES, GOOD)
        self.assertTrue(d.allowed)
        self.assertEqual(d.failed, ())

    def test_each_rule_can_fail_independently(self):
        cases = {
            "score": {"match_score": 84.9}, "remote": {"remote": False},
            "salary": {"salary": 99999}, "level": {"experience_level": "SENIOR"},
            "blacklist": {"blacklisted_company": True},
            "clearance": {"clearance_required": True},
        }
        for rid, patch in cases.items():
            with self.subTest(rid):
                self.assertEqual(list(failed({**GOOD, **patch})), [rid])

    def test_boundaries(self):
        self.assertTrue(evaluate_rules(ISSUE_RULES, {**GOOD, "match_score": 85}).allowed)
        self.assertTrue(evaluate_rules(ISSUE_RULES, {**GOOD, "salary": 100000}).allowed)

    def test_salary_unknown_allowed_only_when_configured(self):
        self.assertTrue(evaluate_rules(ISSUE_RULES, {**GOOD, "salary": None}).allowed)
        no_unknown = copy.deepcopy(ISSUE_RULES)
        no_unknown[2]["allow_unknown"] = False
        self.assertEqual(failed({**GOOD, "salary": None}, no_unknown),
                         {"salary": re_.RULE_FACT_UNKNOWN})

    def test_missing_facts_fail_closed(self):
        facts = dict(GOOD)
        del facts["clearance_required"]
        self.assertEqual(failed(facts), {"clearance": re_.RULE_FACT_UNKNOWN})

    def test_malformed_facts_fail_closed_not_coerced(self):
        for patch in ({"match_score": "99"}, {"match_score": True}, {"remote": "true"},
                      {"remote": 1}, {"experience_level": "senior"},
                      {"match_score": float("nan")}, {"match_score": float("inf")},
                      {"match_score": 10 ** 400}, {"salary": "120000"}):
            with self.subTest(patch):
                self.assertFalse(evaluate_rules(ISSUE_RULES, {**GOOD, **patch}).allowed)

    def test_non_finite_configuration_values_are_rejected_not_crashed(self):
        for value in (10 ** 400, float("nan"), float("inf")):
            rules = [{"id": "a", "field": "match_score", "op": "gte", "value": value}]
            with self.subTest(value=repr(value)), self.assertRaises(
                    RuleConfigurationError):
                evaluate_rules(rules, GOOD)

    def test_no_short_circuit_reports_all_failures(self):
        self.assertEqual(len(failed({**GOOD, "remote": False, "match_score": 1})), 2)

    def test_set_membership_and_equality_are_type_strict(self):
        r = [{"id": "a", "field": "country", "op": "in", "value": ["CA", "US"]},
             {"id": "b", "field": "source", "op": "not_in", "value": ["bad"]},
             {"id": "c", "field": "n", "op": "eq", "value": 1}]
        self.assertTrue(evaluate_rules(r, {"country": "CA", "source": "x", "n": 1}).allowed)
        self.assertEqual(failed({"country": "FR", "source": "bad", "n": True}, r).keys(),
                         {"a", "b", "c"})

    def test_invalid_configuration_raises(self):
        bad = [
            [], "x", [{"id": "a", "field": "f", "op": "regex", "value": 1}],
            [{"id": "a", "field": "f", "op": "gte", "value": "1"}],
            [{"id": "a", "field": "f", "op": "gte", "value": float("inf")}],
            [{"id": "a", "field": "f", "op": "is_true", "value": True}],
            [{"id": "a", "field": "f", "op": "level_below", "value": "boss"}],
            [{"id": "a", "field": "f", "op": "in", "value": []}],
            [{"id": "a", "field": "f", "op": "is_true", "allow_unknown": "yes"}],
            [{"id": "a", "field": "f", "op": "is_true", "x": 1}],
            [{"id": "a", "field": "f", "op": "is_true"}, {"id": "a", "field": "g", "op": "is_true"}],
            [{"id": "", "field": "f", "op": "is_true"}],
            [{"id": "a b", "field": "f", "op": "is_true"}],
        ]
        for rules in bad:
            with self.subTest(rules=rules), self.assertRaises(RuleConfigurationError):
                evaluate_rules(rules, {})
        with self.assertRaises(RuleConfigurationError):
            evaluate_rules(ISSUE_RULES, [])

    def test_validation_is_idempotent(self):
        once = re_.validate_rules(ISSUE_RULES)
        self.assertEqual(re_.validate_rules(once), once)
        self.assertTrue(evaluate_rules(once, GOOD).allowed)

    def test_inputs_not_mutated_and_deterministic(self):
        rules, facts = copy.deepcopy(ISSUE_RULES), copy.deepcopy(GOOD)
        a, b = evaluate_rules(rules, facts), evaluate_rules(rules, facts)
        self.assertEqual(a, b)
        self.assertEqual((rules, facts), (ISSUE_RULES, GOOD))


if __name__ == "__main__":
    unittest.main()
