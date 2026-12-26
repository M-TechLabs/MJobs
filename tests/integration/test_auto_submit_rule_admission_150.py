"""MJ-REQ-150: saved AUTO_SUBMIT mode consumes the rule at final admission."""
from __future__ import annotations

import unittest
from unittest.mock import patch

from sqlalchemy import func, select, update

from packages.domain.safety import Policy
from packages.persistence import models as m
from packages.persistence.application_automation_modes import (
    ApplicationAutomationModeError,
    read_application_automation_mode,
    set_application_automation_mode,
)
from services.applications import auto_submit_facts
from services.applications.auto_submit_rule import MINIMUM_APPLICATION_ADAPTER_CONFIDENCE
from services.applications.submission_admission import authorize_submission
from tests.integration import test_live_submission_intent_admission as fixture_support

GOOD_FACTS = {
    "match_score": 92.0,
    "application_adapter_confidence": 96,
    "required_questions_resolved": True,
    "sensitive_review_required": False,
    "captcha": False,
    "duplicate_application": False,
    "source_autosubmit_enabled": True,
}


class AutoSubmitRuleAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture_support.LiveSubmissionIntentAdmissionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)

    def _select_mode(self, mode, revision=0, request_id=None):
        with patch(
                "packages.persistence.application_automation_modes."
                "configured_submission_policy",
                return_value=Policy(external_submissions_enabled=True)):
            return set_application_automation_mode(
                self.fixture.store, "fixture", self.fixture.application_id,
                mode=mode, expected_revision=revision,
                request_id=request_id or f"select-{mode}-{revision}")

    def _authorize(self, receipt_id, policy=None, *, confidence=100):
        fixture = self.fixture
        with patch(
                "services.applications.submission_admission._utc_now",
                return_value=fixture.now):
            return authorize_submission(
                fixture.store, fixture.application_id, confidence=confidence,
                policy=fixture.policy if policy is None else policy,
                intent_receipt_id=receipt_id,
            )

    def _counts(self):
        with self.fixture.store.engine.connect() as connection:
            return (
                connection.execute(
                    select(func.count()).select_from(m.attempts)).scalar_one(),
                connection.execute(
                    select(func.count()).select_from(m.operations)).scalar_one(),
                connection.execute(select(func.count()).select_from(m.audit).where(
                    m.audit.c.action == "SUBMITTING")).scalar_one(),
                self.fixture.consumption_count(),
            )

    def test_default_policy_keeps_auto_submit_unavailable(self):
        projection = read_application_automation_mode(
            self.fixture.store, "fixture", self.fixture.application_id)
        options = {item["mode"]: item for item in projection["available_modes"]}
        self.assertEqual(options["AUTO_SUBMIT"], {
            "mode": "AUTO_SUBMIT", "available": False,
            "reason": "EXTERNAL_SUBMISSION_DISABLED",
        })
        with self.assertRaises(ApplicationAutomationModeError) as caught:
            set_application_automation_mode(
                self.fixture.store, "fixture", self.fixture.application_id,
                mode="AUTO_SUBMIT", expected_revision=0,
                request_id="auto-disabled")
        self.assertEqual(
            caught.exception.code,
            "AUTO_SUBMIT_UNAVAILABLE_EXTERNAL_SUBMISSION_DISABLED")
        self.assertIsNone(read_application_automation_mode(
            self.fixture.store, "fixture", self.fixture.application_id)["mode"])

    def test_saved_auto_submit_mode_refuses_when_rule_fails_without_side_effects(self):
        self._select_mode("AUTO_SUBMIT")
        self.fixture.grant(receipt_id="auto-submit-denied")
        before = self._counts()
        decision = self._authorize("auto-submit-denied")
        self.assertFalse(decision.allowed)
        self.assertIn("AUTO_SUBMIT_RULE_DENIED", decision.reasons)
        self.assertIn(
            "AUTO_SUBMIT_RULE_application_adapter_confidence_RULE_FACT_UNKNOWN",
            decision.reasons,
        )
        self.assertIn("AUTO_SUBMIT_RULE_captcha_RULE_FACT_UNKNOWN",
                      decision.reasons)
        self.assertEqual(self._counts(), before)
        self.assertEqual(
            self.fixture.store.application(self.fixture.application_id)["state"],
            "READY_TO_SUBMIT",
        )
        self.fixture.route_probe.assert_not_called()

    def _check_derived_denial(self, provider, *, captcha):
        fixture = self.fixture
        application = fixture.store.application(fixture.application_id)
        # Keep the synthetic .example destination. Only the registry key changes.
        with fixture.store.engine.begin() as connection:
            connection.execute(update(m.routes).where(
                m.routes.c.id == application["route_id"]).values(provider=provider))
        self._select_mode("AUTO_SUBMIT")
        fixture.grant()
        if captcha is not None:
            auto_submit_facts.record_captcha_observation(
                fixture.store, "fixture", fixture.application_id, detected=captcha)

        before = self._counts()
        with fixture.store.engine.connect() as connection:
            facts, basis = auto_submit_facts.build_auto_submit_facts(
                connection, application,
                external_submissions_enabled=fixture.policy.external_submissions_enabled)
        confidence = facts["application_adapter_confidence"]
        self.assertEqual(basis["application_adapter_confidence"], "ADAPTER_CONFIDENCE_VERIFIED")
        self.assertEqual(confidence, 80)
        self.assertEqual(MINIMUM_APPLICATION_ADAPTER_CONFIDENCE, 96)
        self.assertGreaterEqual(facts["match_score"], 92)
        self.assertIs(facts["required_questions_resolved"], True)
        self.assertIs(facts["sensitive_review_required"], False)
        self.assertIs(facts["duplicate_application"], False)
        self.assertIs(facts["source_autosubmit_enabled"], True)
        self.assertIs(facts["captcha"], captcha)
        self.assertEqual(basis["captcha"], "NO_CAPTCHA_OBSERVATION" if captcha is None
                         else "CURRENT_CAPTCHA_OBSERVATION")

        expected = (
            "AUTO_SUBMIT_RULE_DENIED",
            "AUTO_SUBMIT_RULE_application_adapter_confidence_RULE_FAILED",
        )
        if captcha is None:
            expected += ("AUTO_SUBMIT_RULE_captcha_RULE_FACT_UNKNOWN",)
        elif captcha:
            expected += ("AUTO_SUBMIT_RULE_captcha_RULE_FAILED",)
        decision = self._authorize(fixture.receipt_id, confidence=confidence)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reasons, expected)
        self.assertEqual(self._counts(), before)
        self.assertEqual(fixture.store.application(fixture.application_id), application)
        fixture.route_probe.assert_not_called()

    def test_greenhouse_denied_on_confidence_alone(self):
        self._check_derived_denial("greenhouse", captcha=False)

    def test_lever_denied_on_confidence_alone(self):
        self._check_derived_denial("lever", captcha=False)

    def test_ashby_denied_on_confidence_alone(self):
        self._check_derived_denial("ashby", captcha=False)

    def test_missing_captcha_observation_also_denies_admission(self):
        self._check_derived_denial("greenhouse", captcha=None)

    def test_detected_captcha_also_denies_admission(self):
        self._check_derived_denial("greenhouse", captcha=True)

    def test_other_modes_keep_existing_admission_when_rule_fails(self):
        self._select_mode("REVIEW_BEFORE_SUBMIT")
        self.fixture.grant(receipt_id="review-admitted")
        decision = self._authorize("review-admitted")
        self.assertTrue(decision.allowed, decision.reasons)
        self.assertEqual(
            self.fixture.store.application(self.fixture.application_id)["state"],
            "SUBMITTING",
        )

    def test_rule_is_the_consuming_gate_for_saved_auto_submit_mode(self):
        """Synthetic wiring control only. No current verified adapter scores 96."""
        self._select_mode("AUTO_SUBMIT")
        self.fixture.grant(receipt_id="auto-submit-allowed")
        with patch.object(
                auto_submit_facts, "build_auto_submit_facts",
                return_value=(dict(GOOD_FACTS), {
                    name: "SYNTHETIC_TEST_EVIDENCE" for name in GOOD_FACTS
                })) as build:
            decision = self._authorize("auto-submit-allowed")
        self.assertTrue(decision.allowed, decision.reasons)
        build.assert_called_once()
        self.assertIs(build.call_args.kwargs["external_submissions_enabled"], True)

    def test_default_policy_refuses_before_rule_consumption(self):
        self._select_mode("AUTO_SUBMIT")
        self.fixture.grant(receipt_id="auto-submit-default-policy")
        with patch.object(
                auto_submit_facts, "build_auto_submit_facts") as build:
            decision = self._authorize(
                "auto-submit-default-policy", policy=Policy())
        self.assertFalse(decision.allowed)
        self.assertIn("EXTERNAL_SUBMISSION_DISABLED", decision.reasons)
        build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
