"""API proof for MJ-REQ-124 first-run default automation policy readback."""

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


DEFAULT_SWITCHES = {
    "discovery_enabled": True,
    "company_discovery_enabled": True,
    "ai_processing_enabled": False,
    "document_generation_enabled": True,
    "application_prep_enabled": True,
    "auto_submit_enabled": False,
}


class DefaultAutomationPolicy124ApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-default-policy-124-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'policy-124.db').as_posix()}",
        )
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(deepcopy(PROFILE))
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def test_settings_expose_all_six_first_run_defaults_with_submission_off(self):
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["external_submission_enabled"], False)
        policy = body["default_automation_policy"]
        self.assertEqual(policy["discovery"], "ON")
        self.assertEqual(policy["scoring"], "ON")
        self.assertEqual(policy["resume_tailoring"], "ON")
        self.assertEqual(policy["cover_letter_generation"], "ON")
        self.assertEqual(policy["form_preparation"], "ON")
        self.assertEqual(policy["final_unattended_submission"], "OFF")
        self.assertIs(
            policy["final_unattended_submission_requires_explicit_user_enablement"],
            True,
        )
        self.assertIs(policy["external_submission_enabled"], False)

    def test_profile_policy_readback_projects_explicit_opt_in_but_stays_off(self):
        read = self.client.get(
            "/profiles/fixture/automation-switches",
        )
        self.assertEqual(read.status_code, 200, read.text)
        before = read.json()
        self.assertEqual(before["switches"], DEFAULT_SWITCHES)
        policy = before["automation_policy"]
        self.assertEqual(
            policy["first_run_defaults"],
            self.client.get("/settings").json()["default_automation_policy"],
        )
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

        saved = self.client.put(
            "/profiles/fixture/automation-switches",
            json={
                "expected_version": before["version"],
                "switches": {**DEFAULT_SWITCHES, "auto_submit_enabled": True},
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        saved_body = saved.json()
        self.assertIs(saved_body["switches"]["auto_submit_enabled"], True)
        current = saved_body["automation_policy"]["current"][
            "final_unattended_submission"
        ]
        self.assertIs(current["user_explicitly_enabled"], True)
        self.assertEqual(current["deployment_submission_policy"], "OFF")
        self.assertEqual(current["effective"], "OFF")
        self.assertEqual(current["reason"], "EXTERNAL_SUBMISSION_DISABLED")
        self.assertIs(
            saved_body["automation_policy"]["external_submission_enabled"],
            False,
        )
        self.assertIs(
            self.client.get("/settings").json()["external_submission_enabled"],
            False,
        )


if __name__ == "__main__":
    unittest.main()
