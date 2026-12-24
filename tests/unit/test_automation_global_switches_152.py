import unittest

from pydantic import ValidationError

from packages.domain.profile import AutomationGlobalSwitches, JobPreferences
from services.automation.global_switches import (
    GlobalAutomationSwitchDisabled,
    require_operation_global_switches,
)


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

    def test_every_switch_governed_operation_without_profile_binding_fails_closed(self):
        class Store:
            def __init__(self):
                self.reads = []

            def profile(self, profile_id):
                self.reads.append(profile_id)
                return {
                    "preferences": {
                        "automation_switches": {
                            "discovery_enabled": True,
                            "company_discovery_enabled": True,
                            "ai_processing_enabled": True,
                            "document_generation_enabled": True,
                            "application_prep_enabled": True,
                            "auto_submit_enabled": False,
                        },
                    },
                }

        cases = (
            ("AI_EVALUATE_QUEUED", {}, "AUTOMATION_AI_PROCESSING_DISABLED"),
            ("PREPARE", {}, "AUTOMATION_APPLICATION_PREP_DISABLED"),
            ("RESUME_EXTRACT_QUEUED", {}, "AUTOMATION_DOCUMENT_GENERATION_DISABLED"),
            ("UPLOADED_RESUME_COMPARE_QUEUED", {}, "AUTOMATION_DOCUMENT_GENERATION_DISABLED"),
            ("COMPANY_SOURCE_REFRESH", {"profile_ids": []}, "AUTOMATION_COMPANY_DISCOVERY_DISABLED"),
            ("COMPANY_DISCOVER", {"profile_id": None}, "AUTOMATION_COMPANY_DISCOVERY_DISABLED"),
        )
        for kind, params, expected_code in cases:
            with self.subTest(kind=kind):
                store = Store()
                with self.assertRaises(GlobalAutomationSwitchDisabled) as raised:
                    require_operation_global_switches(store, {
                        "kind": kind,
                        "entity_id": "",
                        "params": params,
                    })
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(store.reads, [])


if __name__ == "__main__":
    unittest.main()
