from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from apps.api.main import create_app
from packages.persistence import models as m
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


class AutomationGlobalSwitchesApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-automation-switches-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'profile.db').as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_id = "automation-switch-profile"
        self.store.save_profile(deepcopy(PROFILE) | {"id": self.profile_id})
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _switch_read(self, profile_id=None):
        response = self.client.get(
            f"/profiles/{profile_id or self.profile_id}/automation-switches",
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _save_switches(self, switches, profile_id=None, expected_version=None):
        selected = profile_id or self.profile_id
        current = self._switch_read(selected)
        response = self.client.put(
            f"/profiles/{selected}/automation-switches",
            json={
                "expected_version": expected_version or current["version"],
                "switches": switches,
            },
        )
        return response

    def _profile_payload(self):
        profile = self.store.profile(self.profile_id)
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
        )} | {"facts": facts, "expected_version": profile["version"]}

    def _work_counts(self):
        with self.store.engine.connect() as connection:
            return {
                table.name: connection.execute(
                    select(func.count()).select_from(table),
                ).scalar_one()
                for table in (m.operations, m.company_discovery_requests)
            }

    def test_defaults_are_safe_and_isolated_by_profile(self):
        self.assertEqual(self._switch_read()["switches"], DEFAULT_SWITCHES)

        second_id = "automation-switch-profile-2"
        self.store.save_profile(deepcopy(PROFILE) | {"id": second_id})
        self.assertEqual(self._switch_read(second_id)["switches"], DEFAULT_SWITCHES)

    def test_switches_save_with_profile_version_and_survive_legacy_profile_update(self):
        before = self._switch_read()
        before_profile_version = self.store.profile(self.profile_id)["version"]
        updated = {**DEFAULT_SWITCHES, "discovery_enabled": False}
        saved = self._save_switches(updated)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotEqual(saved.json()["version"], before["version"])
        self.assertEqual(
            self.store.profile(self.profile_id)["version"],
            before_profile_version,
        )
        self.assertEqual(self._switch_read()["switches"], updated)

        legacy_payload = self._profile_payload()
        legacy_payload["preferences"].pop("automation_switches")
        old_client_save = self.client.put("/profiles", json=legacy_payload)
        self.assertEqual(old_client_save.status_code, 200, old_client_save.text)
        self.assertEqual(self._switch_read()["switches"], updated)

    def test_stale_full_profile_save_cannot_revert_newer_switches(self):
        stale_payload = self._profile_payload()
        self.assertFalse(
            stale_payload["preferences"]["automation_switches"][
                "ai_processing_enabled"
            ],
        )
        current = self._switch_read()
        saved = self._save_switches({
            **current["switches"], "ai_processing_enabled": True,
        })
        self.assertEqual(saved.status_code, 200, saved.text)

        stale_payload["name"] = "Stale editor save"
        stale = self.client.put("/profiles", json=stale_payload)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertTrue(self._switch_read()["switches"]["ai_processing_enabled"])
        self.assertNotEqual(
            self.store.profile(self.profile_id)["name"], "Stale editor save",
        )

        fresh_payload = self._profile_payload()
        fresh_payload["name"] = "Fresh editor save"
        fresh = self.client.put("/profiles", json=fresh_payload)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        self.assertTrue(self._switch_read()["switches"]["ai_processing_enabled"])
        self.assertEqual(
            self.store.profile(self.profile_id)["name"], "Fresh editor save",
        )

    def test_invalid_switch_values_and_stale_profile_versions_are_rejected(self):
        before = self._switch_read()
        invalid = {**DEFAULT_SWITCHES, "ai_processing_enabled": 1}
        rejected = self._save_switches(invalid)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(self._switch_read()["version"], before["version"])

        stale = self._save_switches(
            {**DEFAULT_SWITCHES, "discovery_enabled": False},
            expected_version="f" * 64,
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(self._switch_read()["version"], before["version"])

    def test_off_switches_reject_work_before_queue_side_effects(self):
        cases = [
            ("discovery_enabled", "POST", "/discovery", {
                "profile_id": self.profile_id,
            }),
            ("discovery_enabled", "POST", "/sources/missing/collect", {
                "profile_id": self.profile_id,
            }),
            ("company_discovery_enabled", "POST", "/companies/discovery", {
                "company_name": "Example Company",
                "reason": "USER_ADDED_COMPANY",
                "profile_id": self.profile_id,
            }),
            ("ai_processing_enabled", "POST",
             f"/profiles/{self.profile_id}/ai-cost-plan/evaluate/queued", {
                 "request_id": "automation-switch-test",
             }),
            ("document_generation_enabled", "POST", "/applications", {
                "profile_id": self.profile_id, "job_id": "a" * 64,
            }),
            ("application_prep_enabled", "POST", "/applications", {
                "profile_id": self.profile_id, "job_id": "b" * 64,
            }),
        ]
        for switch_name, method, path, body in cases:
            with self.subTest(switch=switch_name):
                self._save_switches({**DEFAULT_SWITCHES, switch_name: False})
                before = self._work_counts()
                response = self.client.request(method, path, json=body)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(self._work_counts(), before)

    def test_pause_all_refuses_switch_governed_work_only_for_selected_profile(self):
        switches = {**DEFAULT_SWITCHES, "ai_processing_enabled": True}
        other = "unpaused"
        self.store.save_profile(deepcopy(PROFILE) | {"id": other})
        invalid = self._save_switches({**switches, "paused": "true"})
        self.assertEqual(invalid.status_code, 422)
        saved = self._save_switches({**switches, "paused": True})
        self.assertEqual(saved.status_code, 200, saved.text)
        current = saved.json()["automation_policy"]["current"]
        self.assertEqual(current["discovery"], "OFF")
        self.assertEqual(current["scoring"], "OFF")
        self.assertEqual(current["form_preparation"], "OFF")
        self.assertEqual(current["application_preparation"], "OFF")
        self.assertEqual(current["document_generation"], "OFF")
        self.assertEqual(current["final_unattended_submission"]["effective"], "OFF")
        self.assertEqual(self._switch_read(other)["switches"], DEFAULT_SWITCHES)
        before = self._work_counts()
        for path, params, code in (
            ("/discovery", {}, "AUTOMATION_DISCOVERY_DISABLED"),
            ("/companies/discovery", {"company_name": "Example Company",
                                      "reason": "USER_ADDED_COMPANY"},
             "AUTOMATION_COMPANY_DISCOVERY_DISABLED"),
            ("/applications", {"job_id": "a" * 64}, "AUTOMATION_APPLICATION_PREP_DISABLED"),
            (f"/profiles/{self.profile_id}/ai-cost-plan/evaluate/queued",
             {"request_id": "paused-ai"}, "AUTOMATION_AI_PROCESSING_DISABLED"),
        ):
            with self.subTest(path=path):
                if not path.startswith("/profiles/"):
                    params["profile_id"] = self.profile_id
                response = self.client.post(path, json=params)
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["detail"]["code"], code)
                self.assertEqual(self._work_counts(), before)
        updated = self._save_switches({**switches, "discovery_enabled": False})
        self.assertTrue(updated.json()["switches"]["paused"])
        resumed = self._save_switches({**updated.json()["switches"], "paused": False})
        self.assertEqual(resumed.json()["switches"], {**switches, "discovery_enabled": False})

    def test_global_company_switch_does_not_override_profile_company_policy(self):
        payload = self._profile_payload()
        payload["preferences"]["company_discovery"]["company_discovery_enabled"] = False
        saved_profile = self.client.put("/profiles", json=payload)
        self.assertEqual(saved_profile.status_code, 200, saved_profile.text)
        before = self._work_counts()

        response = self.client.post("/companies/discovery", json={
            "company_name": "Example Company",
            "reason": "USER_ADDED_COMPANY",
            "profile_id": self.profile_id,
        })

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self._work_counts(), before)

    def test_company_discovery_requires_a_known_profile(self):
        before = self._work_counts()
        missing_profile = self.client.post("/companies/discovery", json={
            "company_name": "Example Company",
            "reason": "USER_ADDED_COMPANY",
        })
        self.assertEqual(missing_profile.status_code, 422, missing_profile.text)
        invalid_profile = self.client.post("/companies/discovery", json={
            "company_name": "Example Company",
            "reason": "USER_ADDED_COMPANY",
            "profile_id": "",
        })
        self.assertEqual(invalid_profile.status_code, 422, invalid_profile.text)
        unknown_profile = self.client.post("/companies/discovery", json={
            "company_name": "Example Company",
            "reason": "USER_ADDED_COMPANY",
            "profile_id": "missing-profile",
        })
        self.assertEqual(unknown_profile.status_code, 404, unknown_profile.text)
        self.assertEqual(self._work_counts(), before)

    def test_company_discovery_switch_isolated_to_selected_profile(self):
        second_id = "automation-switch-profile-2"
        self.store.save_profile(deepcopy(PROFILE) | {"id": second_id})
        first_switches = {
            **DEFAULT_SWITCHES, "company_discovery_enabled": False,
        }
        self.assertEqual(
            self._save_switches(first_switches).status_code, 200,
        )
        self.assertEqual(
            self._switch_read(second_id)["switches"], DEFAULT_SWITCHES,
        )

        request = {
            "company_name": "Example Company",
            "company_website": "https://employer.example/",
            "reason": "USER_ADDED_COMPANY",
        }
        blocked = self.client.post(
            "/companies/discovery",
            json={**request, "profile_id": self.profile_id},
        )
        self.assertEqual(blocked.status_code, 409, blocked.text)
        before_enabled_profile = self._work_counts()

        queued = self.client.post(
            "/companies/discovery",
            json={**request, "profile_id": second_id},
        )

        self.assertEqual(queued.status_code, 202, queued.text)
        self.assertIsNotNone(queued.json()["operation_id"])
        self.assertGreater(
            self._work_counts()[m.operations.name],
            before_enabled_profile[m.operations.name],
        )

    def test_auto_submit_preference_never_enables_external_submission(self):
        saved = self._save_switches({
            **DEFAULT_SWITCHES, "auto_submit_enabled": True,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertTrue(self._switch_read()["switches"]["auto_submit_enabled"])

        settings = self.client.get("/settings")
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertIs(settings.json()["external_submission_enabled"], False)


if __name__ == "__main__":
    unittest.main()
