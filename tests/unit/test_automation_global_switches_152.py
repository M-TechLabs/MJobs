import unittest

from pydantic import ValidationError

from packages.domain.profile import AutomationGlobalSwitches, JobPreferences


class AutomationGlobalSwitchesTests(unittest.TestCase):
    def test_defaults_match_the_safe_automation_posture(self):
        switches = AutomationGlobalSwitches()

        self.assertEqual(switches.model_dump(), {
            "discovery_enabled": True,
            "company_discovery_enabled": True,
            "ai_processing_enabled": False,
            "document_generation_enabled": True,
            "application_prep_enabled": True,
            "auto_submit_enabled": False,
        })

    def test_switches_require_strict_booleans_and_known_fields(self):
        with self.assertRaises(ValidationError):
            AutomationGlobalSwitches.model_validate({"ai_processing_enabled": 1})
        with self.assertRaises(ValidationError):
            AutomationGlobalSwitches.model_validate({"real_submissions_enabled": True})

    def test_preferences_project_legacy_switch_defaults(self):
        preferences = JobPreferences.model_validate({})

        self.assertEqual(
            preferences.automation_switches,
            AutomationGlobalSwitches(),
        )


if __name__ == "__main__":
    unittest.main()
