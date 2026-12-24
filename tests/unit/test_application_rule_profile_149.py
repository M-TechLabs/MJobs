"""MJ-REQ-149 profile-owned rule configuration: validation and gate precedence."""
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select, update

from packages.domain.application_rules import ApplicationRuleSettings
from packages.domain.profile import JobPreferences
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import rule_gate as rg
from services.applications.rule_engine import RuleConfigurationError, validate_rules
from tests.integration.test_spine import PROFILE

ALLOW = [{"id": "ok", "field": "match_score", "op": "gte", "value": 0}]
DENY = [{"id": "never", "field": "match_score", "op": "gte", "value": 101}]
ENV_ALLOW = {rg.ENABLED_SETTING_NAME: "true", rg.RULES_SETTING_NAME: '[{"id":"ok","field":"match_score","op":"gte","value":0}]'}
ENV_DENY = {rg.ENABLED_SETTING_NAME: "true", rg.RULES_SETTING_NAME: '[{"id":"never","field":"match_score","op":"gte","value":101}]'}
JOB = {"id": "j1", "company_id": "c1", "remote_type": "REMOTE_US", "attributes": {}}
MATCH = {"score": 90}


def profile_with(rules_enabled, rules):
    return {"preferences": {"application_rules": {"enabled": rules_enabled, "rules": rules}}}


class ApplicationRuleSettingsTests(unittest.TestCase):
    def test_default_profile_preferences_include_disabled_empty_rules(self):
        preferences = JobPreferences.model_validate({})
        self.assertEqual(preferences.application_rules.model_dump(), {
            "enabled": False, "rules": [],
        })
        # Default disabled/empty rules preserve the legacy serialized shape.
        self.assertNotIn("application_rules", JobPreferences().model_dump())
        configured = JobPreferences.model_validate({
            "application_rules": {"enabled": True, "rules": ALLOW},
        }).model_dump()
        self.assertEqual(configured["application_rules"]["enabled"], True)

    def test_settings_normalize_to_plain_json_rule_dicts(self):
        settings = ApplicationRuleSettings.model_validate({
            "enabled": True,
            "rules": [
                {"id": "country", "field": "country", "op": "in", "value": ["US", "CA"]},
                {"id": "remote", "field": "remote", "op": "is_true"},
            ],
        })
        dumped = settings.model_dump()
        self.assertEqual(dumped, {
            "enabled": True,
            "rules": [
                {"id": "country", "field": "country", "op": "in",
                 "value": ["US", "CA"], "allow_unknown": False},
                {"id": "remote", "field": "remote", "op": "is_true",
                 "allow_unknown": False},
            ],
        })
        self.assertIsInstance(dumped["rules"][0]["value"], list)
        self.assertEqual(ApplicationRuleSettings.model_validate(dumped), settings)

    def test_settings_reject_engine_invalid_configurations(self):
        bad = [
            {"enabled": True, "rules": []},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "bogus"}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "gte", "value": "85"}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "gte", "value": True}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "gte", "value": float("nan")}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "is_true", "value": True}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "eq"}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "in", "value": []}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "eq", "value": 1},
                                        {"id": "a", "field": "g", "op": "eq", "value": 2}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "eq", "value": 1, "x": 1}]},
            {"enabled": True, "rules": [{"id": "a", "field": "f", "op": "eq", "value": 1}] * 51},
            {"enabled": 1, "rules": ALLOW},
            {"enabled": False, "rules": "not-a-list"},
            {"enabled": False, "rules": [], "extra": True},
        ]
        for value in bad:
            with self.subTest(value=repr(value)[:90]), self.assertRaises(ValidationError):
                ApplicationRuleSettings.model_validate(value)

    def test_settings_validation_agrees_with_rule_engine(self):
        cases = [
            ALLOW,
            [{"id": "a", "field": "f", "op": "ne", "value": "x", "allow_unknown": True}],
            [{"id": "a", "field": "f", "op": "level_below", "value": "SENIOR"}],
            [{"id": "a", "field": "f", "op": "salary_minimum", "value": 100000}],
            [{"id": "a", "field": "f", "op": "gte", "value": 10 ** 400}],
        ]
        for rules in cases:
            with self.subTest(rules=repr(rules)[:90]):
                try:
                    validate_rules(rules)
                    engine_ok = True
                except RuleConfigurationError:
                    engine_ok = False
                try:
                    ApplicationRuleSettings.model_validate({"enabled": True, "rules": rules})
                    settings_ok = True
                except ValidationError:
                    settings_ok = False
                self.assertEqual(settings_ok, engine_ok)


class RuleGateProfilePrecedenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="mjobs-rule-profile-")
        self.addCleanup(tmp.cleanup)
        self.store = Store(f"sqlite:///{(Path(tmp.name) / 'rules.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)

    def save_profile(self, profile_id, rules_enabled=None, rules=None):
        profile = deepcopy(PROFILE) | {"id": profile_id}
        if rules_enabled is not None:
            profile["preferences"] = {
                "application_rules": {"enabled": rules_enabled, "rules": rules or []},
            }
        self.store.save_profile(profile)

    def evaluate(self, profile_id, environ):
        with self.store.engine.connect() as connection:
            return rg.evaluate_job_rules(connection, profile_id, JOB, MATCH, environ)

    def test_resolution_layers_and_sources(self):
        allow, deny = validate_rules(ALLOW), validate_rules(DENY)
        enabled = profile_with(True, ALLOW)
        self.assertEqual(rg.resolve_rules({}, enabled), ((allow,), rg.SOURCE_PROFILE))
        self.assertEqual(rg.resolve_rules(ENV_DENY, enabled), ((deny, allow), rg.SOURCE_BOTH))
        for saved in (profile_with(False, ALLOW), profile_with(False, []),
                      {"preferences": {}}, None):
            with self.subTest(saved=saved):
                self.assertEqual(rg.resolve_rules(ENV_DENY, saved),
                                 ((deny,), rg.SOURCE_DEPLOYMENT))
                self.assertEqual(rg.resolve_rules({}, saved), ((), rg.SOURCE_NONE))
                self.assertIsNone(rg.load_rules({}, profile=saved))

    def test_status_reports_effective_rules_and_invalid_configuration(self):
        enabled = profile_with(True, [
            {"id": "country", "field": "country", "op": "in", "value": ["US", "CA"]},
        ])
        status = rg.rule_configuration_status(enabled, {})
        self.assertEqual(status, {
            "active": True,
            "source": rg.SOURCE_PROFILE,
            "rules": [{"id": "country", "field": "country", "op": "in",
                       "value": ["US", "CA"], "allow_unknown": False}],
        })
        self.assertEqual(rg.rule_configuration_status(profile_with(False, []), {}), {
            "active": False, "source": rg.SOURCE_NONE, "rules": [],
        })
        for bad_profile in (
            profile_with(True, []),
            profile_with(True, [{"id": "a", "field": "f", "op": "bogus"}]),
            {"preferences": {"application_rules": "broken"}},
        ):
            with self.subTest(profile=bad_profile):
                with self.assertRaises(RuleConfigurationError):
                    rg.resolve_rules({}, bad_profile)
                self.assertEqual(rg.rule_configuration_status(bad_profile, {}), {
                    "active": True,
                    "source": rg.SOURCE_INVALID,
                    "rules": [],
                    "code": rg.RULES_UNAVAILABLE,
                })

    def test_persisted_profile_rules_apply_without_deployment_env_and_isolate_profiles(self):
        self.save_profile("rules-profile", True, DENY)
        self.save_profile("default-profile")
        denied = self.evaluate("rules-profile", {})
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reasons[0], rg.RULES_DENIED)
        self.assertIsNone(self.evaluate("default-profile", {}))
        self.assertFalse(self.evaluate("rules-profile", ENV_ALLOW).allowed)
        self.assertTrue(self.evaluate("default-profile", ENV_ALLOW).allowed)

    def test_saved_profile_rules_cannot_disable_or_loosen_deployment_rules(self):
        self.save_profile("disabled-profile", False, ALLOW)
        self.save_profile("empty-profile", False, [])
        # Same id as the deployment rule, but a weaker threshold.
        self.save_profile("looser-profile", True, [
            {"id": DENY[0]["id"], "field": "match_score", "op": "gte", "value": 0},
        ])
        for profile_id in ("disabled-profile", "empty-profile", "looser-profile"):
            with self.subTest(profile=profile_id):
                decision = self.evaluate(profile_id, ENV_DENY)
                self.assertFalse(decision.allowed)
                self.assertEqual(decision.reasons[0], rg.RULES_DENIED)

    def test_saved_profile_rules_tighten_deployment_rules(self):
        self.save_profile("tighter-profile", True, DENY)
        self.assertTrue(self.evaluate("absent-profile", ENV_ALLOW).allowed)
        self.assertFalse(self.evaluate("tighter-profile", ENV_ALLOW).allowed)
        both = self.evaluate("tighter-profile", ENV_DENY)
        self.assertFalse(both.allowed)
        self.assertEqual(len(both.reasons), len(set(both.reasons)))

    def test_invalid_deployment_rules_fail_closed_despite_saved_rules(self):
        self.save_profile("saved-profile", True, ALLOW)
        broken = {**ENV_ALLOW, rg.RULES_SETTING_NAME: "{not json"}
        decision = self.evaluate("saved-profile", broken)
        self.assertEqual((decision.allowed, decision.reasons),
                         (False, (rg.RULES_UNAVAILABLE,)))

    def test_corrupt_stored_profile_rules_fail_closed(self):
        self.save_profile("corrupt-profile")
        with self.store.engine.begin() as connection:
            contact = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == "corrupt-profile",
            )).scalar_one()
            contact = deepcopy(contact)
            contact["preferences"]["application_rules"] = {
                "enabled": True, "rules": [{"id": "x", "field": "match_score", "op": "bogus"}],
            }
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.profile_id == "corrupt-profile",
            ).values(contact=contact))
        with self.store.engine.connect() as connection:
            decision = rg.evaluate_job_rules(connection, "corrupt-profile", JOB, MATCH, ENV_ALLOW)
        self.assertEqual((decision.allowed, decision.reasons),
                         (False, (rg.RULES_UNAVAILABLE,)))

    def test_legacy_profile_save_preserves_saved_application_rules(self):
        self.save_profile("preserve-profile", True, ALLOW)
        stored = self.store.profile("preserve-profile")
        self.assertEqual(stored["preferences"]["application_rules"], {
            "enabled": True,
            "rules": [{"id": "ok", "field": "match_score", "op": "gte",
                       "value": 0, "allow_unknown": False}],
        })
        legacy = deepcopy(stored)
        legacy["preferences"].pop("application_rules")
        legacy["name"] = "Synthetic Updated Name"
        self.store.save_profile(legacy, expected_version=stored["version"])
        self.assertEqual(self.store.profile("preserve-profile")["preferences"]["application_rules"],
                         stored["preferences"]["application_rules"])

    def test_application_rules_do_not_change_match_inputs_projection(self):
        base = {"preferences": JobPreferences().model_dump()}
        changed = deepcopy(base)
        changed["preferences"]["application_rules"] = {"enabled": True, "rules": DENY}
        self.assertEqual(Store._match_input_projection(base),
                         Store._match_input_projection(changed))


if __name__ == "__main__":
    unittest.main()
