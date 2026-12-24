"""Explicit final-submission enablement boundary proof for MJ-REQ-124."""

import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store
from services.data_export import export_profile_backup
from services.profile_restore import build_restore_plan
from tests.integration.test_spine import PROFILE


DEFAULT_SWITCHES = {
    "discovery_enabled": True,
    "company_discovery_enabled": True,
    "ai_processing_enabled": False,
    "document_generation_enabled": True,
    "application_prep_enabled": True,
    "auto_submit_enabled": False,
}


class DefaultAutomationPolicyEnablement124Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mjobs-automation-enablement-124-",
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(
            f"sqlite:///{(self.root / 'enablement-124.db').as_posix()}",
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

    def _profile_payload(self, profile):
        facts = [{
            "id": row.get("fact_id", row.get("id")),
            "text": row["text"],
            "source": row["source"],
            "verified": row["verified"],
            "user_approved": row["user_approved"],
            "confidence": row["confidence"],
            "kind": row.get("kind", "skill"),
        } for row in profile["facts"]]
        return {key: deepcopy(profile[key]) for key in (
            "id", "name", "email", "contact", "preferences", "answers",
        )} | {
            "facts": facts,
            "expected_version": profile["version"],
        }

    def _read_profile(self, profile_id="fixture"):
        response = self.client.get(f"/profiles/{profile_id}")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_generic_profile_save_cannot_silently_enable_final_submission(self):
        before = self._read_profile()
        self.assertIs(
            before["preferences"]["automation_switches"]["auto_submit_enabled"],
            False,
        )
        payload = self._profile_payload(before)
        payload["preferences"]["automation_switches"]["auto_submit_enabled"] = True
        rejected = self.client.put("/profiles", json=payload)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(
            rejected.json()["detail"]["code"],
            "AUTO_SUBMIT_REQUIRES_EXPLICIT_SWITCH_SAVE",
        )
        after_reject = self._read_profile()
        self.assertEqual(after_reject, before)
        policy = self.client.get(
            "/profiles/fixture/automation-switches",
        ).json()["automation_policy"]
        self.assertEqual(
            policy["current"]["final_unattended_submission"],
            {
                "user_explicitly_enabled": False,
                "deployment_submission_policy": "OFF",
                "effective": "OFF",
                "reason": "USER_OPT_IN_REQUIRED",
            },
        )

        new_profile = deepcopy(PROFILE)
        new_profile["id"] = "new-silent-auto-submit-profile"
        new_profile.setdefault("preferences", {})
        new_profile["preferences"]["automation_switches"] = {
            **DEFAULT_SWITCHES, "auto_submit_enabled": True,
        }
        creation = self.client.put("/profiles", json=new_profile)
        self.assertEqual(creation.status_code, 409, creation.text)
        self.assertEqual(
            creation.json()["detail"]["code"],
            "AUTO_SUBMIT_REQUIRES_EXPLICIT_SWITCH_SAVE",
        )
        self.assertFalse(any(
            profile["id"] == "new-silent-auto-submit-profile"
            for profile in self.client.get("/profiles").json()["profiles"]
        ))

        switches = self.client.get("/profiles/fixture/automation-switches").json()
        explicitly_enabled = self.client.put(
            "/profiles/fixture/automation-switches",
            json={
                "expected_version": switches["version"],
                "switches": {**DEFAULT_SWITCHES, "auto_submit_enabled": True},
            },
        )
        self.assertEqual(explicitly_enabled.status_code, 200, explicitly_enabled.text)
        enabled_body = explicitly_enabled.json()
        self.assertIs(enabled_body["switches"]["auto_submit_enabled"], True)
        current = enabled_body["automation_policy"]["current"][
            "final_unattended_submission"
        ]
        self.assertIs(current["user_explicitly_enabled"], True)
        self.assertEqual(current["deployment_submission_policy"], "OFF")
        self.assertEqual(current["effective"], "OFF")
        self.assertEqual(current["reason"], "EXTERNAL_SUBMISSION_DISABLED")
        self.assertIs(
            self.client.get("/settings").json()["external_submission_enabled"],
            False,
        )

        # A legacy full-profile editor save that preserves the explicit opt-in
        # remains valid and does not bypass the deployment safety gate.
        preserved = self._read_profile()
        preserved_payload = self._profile_payload(preserved)
        preserved_payload["name"] = "Synthetic Renamed Applicant"
        saved = self.client.put("/profiles", json=preserved_payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(
            self._read_profile()["preferences"]["automation_switches"][
                "auto_submit_enabled"
            ],
            True,
        )
        self.assertIs(
            self.client.get("/settings").json()["external_submission_enabled"],
            False,
        )

    def test_restore_clears_imported_opt_in_and_preserves_other_switches(self):
        switches = self.client.get("/profiles/fixture/automation-switches").json()
        explicit = self.client.put(
            "/profiles/fixture/automation-switches",
            json={
                "expected_version": switches["version"],
                "switches": {
                    **DEFAULT_SWITCHES,
                    "discovery_enabled": False,
                    "auto_submit_enabled": True,
                },
            },
        )
        self.assertEqual(explicit.status_code, 200, explicit.text)
        backup = export_profile_backup(self.store, "fixture")
        self.assertTrue(any(
            version["contact"]["preferences"]["automation_switches"][
                "auto_submit_enabled"
            ] is True
            for version in backup["profile_versions"]
        ))
        plan = build_restore_plan(backup, "restored-policy-profile")
        self.assertIs(
            plan["profile"]["preferences"]["automation_switches"][
                "auto_submit_enabled"
            ],
            False,
        )
        apply_profile_restore(
            self.store, plan, self.root / "restore",
            "restore-automation-policy-124",
        )
        restored = self._read_profile("restored-policy-profile")
        restored_switches = restored["preferences"]["automation_switches"]
        self.assertIs(restored_switches["auto_submit_enabled"], False)
        self.assertIs(restored_switches["discovery_enabled"], False)
        readback = self.client.get(
            "/profiles/restored-policy-profile/automation-switches",
        )
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertIs(readback.json()["switches"]["auto_submit_enabled"], False)
        policy = readback.json()["automation_policy"]
        self.assertEqual(
            policy["current"]["final_unattended_submission"],
            {
                "user_explicitly_enabled": False,
                "deployment_submission_policy": "OFF",
                "effective": "OFF",
                "reason": "USER_OPT_IN_REQUIRED",
            },
        )
        with self.store.engine.connect() as connection:
            versions = connection.execute(
                select(m.profile_versions).where(
                    m.profile_versions.c.profile_id == "restored-policy-profile",
                ),
            ).mappings().all()
        self.assertTrue(versions)
        for version in versions:
            snapshot_switches = version["contact"]["preferences"][
                "automation_switches"
            ]
            self.assertIs(snapshot_switches["auto_submit_enabled"], False)
        source = self._read_profile()
        self.assertIs(
            source["preferences"]["automation_switches"]["auto_submit_enabled"],
            True,
        )


if __name__ == "__main__":
    unittest.main()
