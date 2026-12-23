"""Focused unit proof for the MJ-REQ-124 first-run automation defaults."""

import unittest

from packages.domain.safety import Policy
from services.automation.default_policy import (
    automation_policy_for_profile,
    first_run_default_automation_policy,
)


class DefaultAutomationPolicy124Tests(unittest.TestCase):
    def test_first_run_defaults_are_the_six_named_policy_outcomes(self):
        self.assertEqual(first_run_default_automation_policy(), {
            "schema_version": 1,
            "discovery": "ON",
            "scoring": "ON",
            "resume_tailoring": "ON",
            "cover_letter_generation": "ON",
            "form_preparation": "ON",
            "final_unattended_submission": "OFF",
            "final_unattended_submission_requires_explicit_user_enablement": True,
            "final_unattended_submission_user_opt_in_default": "OFF",
            "deployment_external_submission_policy": "OFF",
            "external_submission_enabled": False,
        })

    def test_fresh_profile_policy_requires_explicit_final_submission_opt_in(self):
        policy = automation_policy_for_profile({"preferences": {}})
        self.assertTrue(policy["explicit_enablement_required"])
        self.assertIs(policy["external_submission_enabled"], False)
        self.assertEqual(policy["current"]["discovery"], "ON")
        self.assertEqual(policy["current"]["scoring"], "ON")
        self.assertEqual(policy["current"]["resume_tailoring"], "ON")
        self.assertEqual(policy["current"]["cover_letter_generation"], "ON")
        self.assertEqual(policy["current"]["form_preparation"], "ON")
        self.assertEqual(
            policy["current"]["final_unattended_submission"],
            {
                "user_explicitly_enabled": False,
                "deployment_submission_policy": "OFF",
                "effective": "OFF",
                "reason": "USER_OPT_IN_REQUIRED",
            },
        )

    def test_explicit_opt_in_remains_inert_while_deployment_policy_is_off(self):
        profile = {"preferences": {
            "automation_switches": {"auto_submit_enabled": True},
        }}
        policy = automation_policy_for_profile(profile)
        current = policy["current"]["final_unattended_submission"]
        self.assertIs(current["user_explicitly_enabled"], True)
        self.assertEqual(current["deployment_submission_policy"], "OFF")
        self.assertEqual(current["effective"], "OFF")
        self.assertEqual(current["reason"], "EXTERNAL_SUBMISSION_DISABLED")
        self.assertIs(policy["external_submission_enabled"], False)

    def test_both_independent_gates_are_required_for_effective_projection(self):
        profile = {"preferences": {
            "automation_switches": {"auto_submit_enabled": True},
        }}
        enabled = automation_policy_for_profile(
            profile, submission_policy=Policy(external_submissions_enabled=True),
        )
        current = enabled["current"]["final_unattended_submission"]
        self.assertIs(current["user_explicitly_enabled"], True)
        self.assertEqual(current["deployment_submission_policy"], "ON")
        self.assertEqual(current["effective"], "ON")
        self.assertIsNone(current["reason"])
        self.assertTrue(enabled["explicit_enablement_required"])

    def test_current_preparation_switch_projects_without_changing_first_run_defaults(self):
        policy = automation_policy_for_profile({"preferences": {
            "form_preparation_enabled": False,
        }})
        self.assertEqual(policy["current"]["form_preparation"], "OFF")
        self.assertEqual(policy["first_run_defaults"]["form_preparation"], "ON")


if __name__ == "__main__":
    unittest.main()
