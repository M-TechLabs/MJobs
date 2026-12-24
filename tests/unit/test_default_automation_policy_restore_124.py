"""Restore safety proof for MJ-REQ-124 final unattended submission opt-in."""

import copy
import unittest

from packages.domain.profile import JobPreferences
from packages.persistence.profile_restore import _validate_plan
from services.profile_restore import build_restore_plan
from tests.unit.test_profile_restore import _payload


class DefaultAutomationPolicyRestore124Tests(unittest.TestCase):
    def _backup_with_imported_opt_in(self):
        payload = _payload()
        switches = JobPreferences().automation_switches.model_dump()
        switches.update({
            "discovery_enabled": False,
            "auto_submit_enabled": True,
        })
        for snapshot in payload["profile_versions"]:
            snapshot["contact"]["preferences"]["automation_switches"] = copy.deepcopy(
                switches,
            )
        # This focused fixture has no document bytes; persistence validation
        # still exercises the full profile/version normalization path.
        for section in ("uploaded_resumes", "resume_revisions", "document_files", "documents"):
            payload[section] = []
        return payload

    def test_restore_plan_clears_imported_final_submission_opt_in_everywhere(self):
        plan = build_restore_plan(
            self._backup_with_imported_opt_in(),
            "restored-automation-policy",
        )
        switches = plan["profile"]["preferences"]["automation_switches"]
        self.assertIs(switches["auto_submit_enabled"], False)
        self.assertIs(switches["discovery_enabled"], False)
        self.assertIs(
            plan["profile"]["preferences"]["form_preparation_enabled"], True,
        )
        self.assertEqual(len(plan["history"]["profile_versions"]), 1)
        for snapshot in plan["history"]["profile_versions"]:
            restored = snapshot["contact"]["preferences"]["automation_switches"]
            self.assertIs(restored["auto_submit_enabled"], False)
            self.assertIs(restored["discovery_enabled"], False)

    def test_persistence_validation_clears_tampered_plan_without_mutating_input(self):
        plan = build_restore_plan(
            self._backup_with_imported_opt_in(),
            "restored-automation-policy",
        )
        tampered = copy.deepcopy(plan)
        tampered["profile"]["preferences"]["automation_switches"][
            "auto_submit_enabled"
        ] = True
        for snapshot in tampered["history"]["profile_versions"]:
            snapshot["contact"]["preferences"]["automation_switches"][
                "auto_submit_enabled"
            ] = True
        original = copy.deepcopy(tampered)
        profile, _, _, _, history, _ = _validate_plan(
            tampered, "automation-restore-request",
        )
        self.assertIs(
            profile["preferences"]["automation_switches"]["auto_submit_enabled"],
            False,
        )
        self.assertIs(
            profile["preferences"]["automation_switches"]["discovery_enabled"],
            False,
        )
        for snapshot in history["profile_versions"]:
            restored = snapshot["contact"]["preferences"]["automation_switches"]
            self.assertIs(restored["auto_submit_enabled"], False)
            self.assertIs(restored["discovery_enabled"], False)
        self.assertEqual(tampered, original)


if __name__ == "__main__":
    unittest.main()
