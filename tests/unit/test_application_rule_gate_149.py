"""MJ-REQ-149 rule gate: persisted-only facts, disabled-by-default, fail closed."""
import json
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import insert

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import rule_gate as rg
from services.applications.rule_engine import RuleConfigurationError

ON = {rg.ENABLED_SETTING_NAME: "true"}
RULES = [
    {"id": "score", "field": "match_score", "op": "gte", "value": 85},
    {"id": "remote", "field": "remote", "op": "is_true"},
    {"id": "salary", "field": "salary", "op": "salary_minimum", "value": 100000,
     "allow_unknown": True},
    {"id": "level", "field": "experience_level", "op": "level_below", "value": "SENIOR"},
    {"id": "blacklist", "field": "blacklisted_company", "op": "is_false"},
    {"id": "clearance", "field": "clearance_required", "op": "is_false",
     "allow_unknown": True},
]


def env(rules=RULES, **extra):
    return {**ON, rg.RULES_SETTING_NAME: json.dumps(rules), **extra}


JOB = {"id": "j1", "company_id": "c1", "remote_type": "REMOTE_US", "attributes": {
    "salary_min": 120000, "salary_period": "YEAR", "salary_source": "EMPLOYER_PROVIDED",
    "salary_currency": "USD", "experience_level": "MID",
    "clearance": {"level": "NONE_STATED", "raw": None, "clause": None}}}


def clr(level):
    return {"level": level, "raw": "x", "clause": "x"}
APP = {"profile_id": "p1"}
MATCH = {"score": 90}


class RuleGateTests(unittest.TestCase):
    def test_pre_application_interface_preserves_rule_decisions(self):
        for configuration in ({}, env(), env([]), env(RULES, MJOBS_APPLICATION_RULES_ENABLED="bad")):
            with self.subTest(configuration=configuration), self.store.engine.connect() as connection:
                self.assertEqual(
                    rg.evaluate_job_rules(connection, "p1", JOB, MATCH, configuration),
                    rg.evaluate_application_rules(connection, APP, JOB, MATCH, configuration),
                )
        self.blacklist()
        with self.store.engine.connect() as connection:
            self.assertFalse(rg.evaluate_job_rules(connection, "p1", JOB, MATCH, env()).allowed)
            self.assertTrue(rg.evaluate_job_rules(connection, "other", JOB, MATCH, env()).allowed)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mjobs-rule-gate-")
        self.addCleanup(tmp.cleanup)
        self.store = Store(f"sqlite:///{(Path(tmp.name) / 'r.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)

    def run_gate(self, environ, job=JOB, match=MATCH, app=APP):
        with self.store.engine.connect() as c:
            return rg.evaluate_application_rules(c, app, job, match, environ)

    def facts(self, job=JOB, match=MATCH):
        with self.store.engine.connect() as c:
            return rg.build_rule_facts(c, APP, job, match)

    def blacklist(self, status="BLACKLISTED", stamp="2026-01-01T00:00:00Z", ident="a1"):
        with self.store.engine.begin() as c:
            c.execute(insert(m.audit).values(
                id=ident, entity_id="p1", action="COMPANY_PREFERENCE", timestamp=stamp,
                payload={"company_id": "c1", "status": status, "request_id": ident}))

    # --- disabled by default -------------------------------------------------
    def test_disabled_by_default_returns_none_even_with_rules_present(self):
        self.assertIsNone(self.run_gate({}))
        self.assertIsNone(self.run_gate({rg.RULES_SETTING_NAME: json.dumps(RULES)}))
        self.assertIsNone(self.run_gate({rg.ENABLED_SETTING_NAME: "false"}))
        self.assertIsNone(self.run_gate({rg.ENABLED_SETTING_NAME: ""}))

    def test_disabled_ignores_broken_rules_and_missing_facts(self):
        self.assertIsNone(self.run_gate({rg.RULES_SETTING_NAME: "{not json"}, job={}))

    # --- facts come only from persisted rows ---------------------------------
    def test_facts_from_persisted_rows(self):
        self.assertEqual(self.facts(), {
            "match_score": 90, "remote": True, "salary": 120000,
            "experience_level": "MID", "blacklisted_company": False,
            "clearance_required": False})
        self.blacklist()
        self.assertTrue(self.facts()["blacklisted_company"])
        self.blacklist("NEUTRAL", stamp="2026-02-01T00:00:00Z", ident="a2")
        self.assertFalse(self.facts()["blacklisted_company"])

    def test_ambiguous_facts_are_unknown_not_inferred(self):
        job = {**JOB, "remote_type": "REMOTE_SPECIFIC_STATES", "attributes": {
            "salary_min": 50, "salary_period": "HOUR", "experience_level": "UNKNOWN",
            "clearance": clr("TOP_SECRET")}}
        facts = self.facts(job, {"score": True})
        self.assertEqual((facts["remote"], facts["salary"], facts["experience_level"],
                          facts["match_score"]), (None, None, None, None))
        self.assertTrue(facts["clearance_required"])
        self.assertIsNone(self.facts({**JOB, "attributes": "garbage"})["salary"])

    # --- evaluation ----------------------------------------------------------
    def test_all_example_rules_pass(self):
        d = self.run_gate(env())
        self.assertEqual((d.allowed, d.reasons), (True, ()))

    def test_each_example_rule_denies(self):
        cases = {
            "score": ({}, {"score": 84}),
            "remote": ({"remote_type": "ONSITE"}, {}),
            "salary": ({"attributes": {**JOB["attributes"], "salary_min": 99999}}, {}),
            "level": ({"attributes": {**JOB["attributes"], "experience_level": "SENIOR"}}, {}),
            "clearance": ({"attributes": {**JOB["attributes"], "clearance": clr("SECRET")}}, {}),
        }
        for rid, (jp, mp) in cases.items():
            with self.subTest(rid):
                d = self.run_gate(env(), job={**JOB, **jp}, match={**MATCH, **mp})
                self.assertFalse(d.allowed)
                self.assertEqual(d.reasons[0], rg.RULES_DENIED)
                self.assertTrue(any(r.startswith(f"APPLICATION_RULE_{rid}_") for r in d.reasons))
        self.blacklist()
        d = self.run_gate(env())
        self.assertFalse(d.allowed)
        self.assertIn("APPLICATION_RULE_blacklist_RULE_FAILED", d.reasons)

    def test_missing_fact_fails_closed_unless_rule_allows_unknown(self):
        strict = [{**RULES[0]}]
        d = self.run_gate(env(strict), match={})
        self.assertEqual(d.reasons, (rg.RULES_DENIED, "APPLICATION_RULE_score_RULE_FACT_UNKNOWN"))
        strict = [{"id": "c", "field": "clearance_required", "op": "is_false"}]
        self.assertTrue(self.run_gate(env(strict)).allowed)  # real NONE_STATED dict
        for bad in (None, {}, {"level": None}, {"level": "BOGUS"}, {"raw": "x"}, "SECRET", 5):
            job = {**JOB, "attributes": {**JOB["attributes"], "clearance": bad}}
            d = self.run_gate(env(strict), job=job)
            self.assertEqual(d.reasons[-1], "APPLICATION_RULE_c_RULE_FACT_UNKNOWN", bad)

    def test_real_persisted_clearance_dicts(self):
        strict = [{"id": "c", "field": "clearance_required", "op": "is_false"}]
        lenient = [{**strict[0], "allow_unknown": True}]
        expected = {"NONE_STATED": False, "SECRET": True, "TOP_SECRET": True,
                    "TS_SCI": True, "PUBLIC_TRUST": True, "OTHER": True}
        for level, required in expected.items():
            job = {**JOB, "attributes": {**JOB["attributes"], "clearance": clr(level)}}
            with self.subTest(level):
                self.assertIs(self.facts(job)["clearance_required"], required)
                self.assertEqual(self.run_gate(env(strict), job=job).allowed, not required)
                self.assertEqual(self.run_gate(env(lenient), job=job).allowed, not required)
        # Unknown stays unknown, so allow_unknown (operator choice) is the only way through.
        job = {**JOB, "attributes": {**JOB["attributes"], "clearance": {"level": "BOGUS"}}}
        self.assertIsNone(self.facts(job)["clearance_required"])
        self.assertFalse(self.run_gate(env(strict), job=job).allowed)

    def test_salary_requires_disclosed_usd_annual(self):
        a = JOB["attributes"]
        cases = [
            ({}, 120000),
            ({"salary_source": "SOURCE_PROVIDED"}, 120000),
            ({"salary_source": "ESTIMATED"}, None),
            ({"salary_source": "UNKNOWN"}, None),
            ({"salary_source": None}, None),
            ({"salary_currency": "EUR"}, None),
            ({"salary_currency": None}, None),
            ({"salary_period": "HOUR"}, None),
            ({"salary_min": -1}, None),
            ({"salary_min": True}, None),
            ({"salary_min": float("nan")}, None),
            ({"salary_min": float("inf")}, None),
            ({"salary_min": 10 ** 400}, None),
        ]
        for patch, expected in cases:
            job = {**JOB, "attributes": {**a, **patch}}
            with self.subTest(patch):
                self.assertEqual(self.facts(job)["salary"], expected)
        missing = {k: v for k, v in a.items() if k != "salary_source"}
        self.assertIsNone(self.facts({**JOB, "attributes": missing})["salary"])
        strict = [{"id": "s", "field": "salary", "op": "salary_minimum", "value": 1}]
        est = {**JOB, "attributes": {**a, "salary_source": "ESTIMATED"}}
        self.assertEqual(self.run_gate(env(strict), job=est).reasons[-1],
                         "APPLICATION_RULE_s_RULE_FACT_UNKNOWN")
        # Non-finite or oversized salary is unknown, not a malformed fact that
        # defeats an explicit allow_unknown rule.
        allow = [{**strict[0], "allow_unknown": True}]
        for bad in (float("nan"), float("inf"), 10 ** 400):
            job = {**JOB, "attributes": {**a, "salary_min": bad}}
            with self.subTest(salary=repr(bad)):
                self.assertTrue(self.run_gate(env(allow), job=job).allowed)

    # --- configuration fail closed -------------------------------------------
    def test_bad_configuration_fails_closed(self):
        bad = [
            {rg.ENABLED_SETTING_NAME: "yes", rg.RULES_SETTING_NAME: json.dumps(RULES)},
            {rg.ENABLED_SETTING_NAME: "TRUE", rg.RULES_SETTING_NAME: json.dumps(RULES)},
            ON,
            {**ON, rg.RULES_SETTING_NAME: "{not json"},
            {**ON, rg.RULES_SETTING_NAME: "[]"},
            {**ON, rg.RULES_SETTING_NAME: '[{"id":"a","field":"f","op":"bogus"}]'},
            {**ON, rg.RULES_SETTING_NAME: "x" * (rg.MAX_RULES_JSON_BYTES + 1)},
        ]
        for environ in bad:
            with self.subTest(environ=str(environ)[:60]):
                d = self.run_gate(environ)
                self.assertEqual((d.allowed, d.reasons), (False, (rg.RULES_UNAVAILABLE,)))
        with self.assertRaises(RuleConfigurationError):
            rg.load_rules(ON)

    def test_fact_source_error_fails_closed(self):
        d = self.run_gate(env(), job={**JOB, "company_id": None}, app={})  # no profile_id
        self.assertEqual(d.reasons, (rg.RULES_UNAVAILABLE,))

    def test_load_is_deterministic(self):
        self.assertEqual(rg.load_rules(env()), rg.load_rules(env()))


if __name__ == "__main__":
    unittest.main()
