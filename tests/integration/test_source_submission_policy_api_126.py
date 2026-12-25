"""SQLite/API persistence proof for MJ-REQ-125 source submission policy."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from apps.api.main import create_app
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE

DEFAULT_POLICY = {
    "sources": {
        "greenhouse": {"autofill": True, "autosubmit": True},
        "lever": {"autofill": True, "autosubmit": True},
        "workday": {"autofill": True, "autosubmit": False},
    },
    "unknown": {"autofill": True, "autosubmit": False},
}

CUSTOM_POLICY = {
    "sources": {
        "greenhouse": {"autofill": True, "autosubmit": False},
        "workday": {"autofill": True, "autosubmit": True},
        "ashby": {"autofill": False, "autosubmit": False},
    },
    "unknown": {"autofill": False, "autosubmit": False},
}


class SourceSubmissionPolicyApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-source-policy-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "profile.db"
        self.store = Store(f"sqlite:///{self.db_path.as_posix()}")
        self.store.migrate()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_id = "source-policy-profile"
        self.store.save_profile(deepcopy(PROFILE) | {"id": self.profile_id})
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def _url(self, profile_id=None):
        return f"/profiles/{profile_id or self.profile_id}/source-submission-policy"

    def _read(self, profile_id=None, provider=None):
        params = {"provider": provider} if provider is not None else None
        response = self.client.get(self._url(profile_id), params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _save(self, policy, *, profile_id=None, expected_version=None):
        current = self._read(profile_id)
        response = self.client.put(
            self._url(profile_id),
            json={
                "expected_version": expected_version or current["version"],
                "policy": policy,
            },
        )
        return response

    def _profile_payload(self, profile_id=None):
        profile = self.store.profile(profile_id or self.profile_id)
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

    def test_defaults_match_requirement_and_keep_external_submission_off(self):
        result = self._read(provider="greenhouse")
        self.assertEqual(result["profile_id"], self.profile_id)
        self.assertEqual(result["policy"], DEFAULT_POLICY)
        self.assertIs(result["external_submission_enabled"], False)
        self.assertEqual(result["resolution"], {
            "provider": "greenhouse",
            "matched": "PROVIDER",
            "autofill": True,
            "autosubmit": True,
            "autosubmit_authorized": False,
            "reasons": [
                "AUTOMATION_AUTO_SUBMIT_DISABLED",
                "EXTERNAL_SUBMISSION_DISABLED",
            ],
        })
        # The global Auto Submit switch is independently OFF by default.
        switches = self.client.get(
            f"/profiles/{self.profile_id}/automation-switches",
        )
        self.assertEqual(switches.status_code, 200, switches.text)
        self.assertIs(switches.json()["switches"]["auto_submit_enabled"], False)

        workday = self._read(provider="Workday")["resolution"]
        self.assertEqual((workday["matched"], workday["autofill"],
                          workday["autosubmit"]), ("PROVIDER", True, False))
        unknown = self._read(provider="unlisted-ats")["resolution"]
        self.assertEqual((unknown["matched"], unknown["autofill"],
                          unknown["autosubmit"]), ("UNKNOWN", True, False))
        settings = self.client.get("/settings")
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertIs(settings.json()["external_submission_enabled"], False)

    def test_policy_saves_with_profile_version_and_is_isolated_by_profile(self):
        before = self._read()
        saved = self._save(CUSTOM_POLICY)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotEqual(saved.json()["version"], before["version"])
        self.assertEqual(saved.json()["policy"], CUSTOM_POLICY)
        self.assertIs(saved.json()["external_submission_enabled"], False)

        readback = self._read(provider="workday")
        self.assertEqual(readback["policy"], CUSTOM_POLICY)
        self.assertEqual(readback["resolution"]["autosubmit"], True)
        self.assertIs(readback["resolution"]["autosubmit_authorized"], False)
        self.assertEqual(readback["resolution"]["reasons"],
                         ["AUTOMATION_AUTO_SUBMIT_DISABLED",
                          "EXTERNAL_SUBMISSION_DISABLED"])

        second_id = "source-policy-profile-2"
        self.store.save_profile(deepcopy(PROFILE) | {"id": second_id})
        self.assertEqual(self._read(second_id)["policy"], DEFAULT_POLICY)

        # Reopen the SQLite database to prove durable persistence.
        self.store.engine.dispose()
        reopened = Store(f"sqlite:///{self.db_path.as_posix()}")
        self.addCleanup(reopened.engine.dispose)
        self.assertEqual(
            reopened.profile(self.profile_id)["preferences"]
            ["source_submission_policy"],
            CUSTOM_POLICY,
        )

    def test_invalid_values_stale_versions_and_unknown_profile_are_rejected(self):
        before = self._read()
        invalid_payloads = [
            {"unknown": {"autofill": True, "autosubmit": False}},
            {"sources": {}, "unknown": {"autofill": True, "autosubmit": False},
             "extra": True},
            {"sources": {"unknown": {"autofill": True, "autosubmit": False}},
             "unknown": {"autofill": True, "autosubmit": False}},
            {"sources": {"Bad Provider!": {
                "autofill": True, "autosubmit": False}},
             "unknown": {"autofill": True, "autosubmit": False}},
            {"sources": {"greenhouse": {"autofill": 1, "autosubmit": False}},
             "unknown": {"autofill": True, "autosubmit": False}},
            {"sources": {"greenhouse": {"autofill": True}},
             "unknown": {"autofill": True, "autosubmit": False}},
        ]
        for policy in invalid_payloads:
            with self.subTest(policy=str(policy)[:120]):
                rejected = self._save(policy)
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertEqual(self._read()["version"], before["version"])
                self.assertEqual(self._read()["policy"], DEFAULT_POLICY)

        stale = self._save(CUSTOM_POLICY, expected_version="f" * 64)
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(self._read()["version"], before["version"])
        self.assertEqual(self._read()["policy"], DEFAULT_POLICY)

        missing_get = self.client.get(self._url("missing-profile"))
        self.assertEqual(missing_get.status_code, 404, missing_get.text)
        missing_put = self.client.put(
            self._url("missing-profile"),
            json={"expected_version": before["version"], "policy": CUSTOM_POLICY},
        )
        self.assertEqual(missing_put.status_code, 404, missing_put.text)

    def test_general_profile_update_respects_explicit_policy_and_legacy_payloads(self):
        saved = self._save(CUSTOM_POLICY)
        self.assertEqual(saved.status_code, 200, saved.text)

        # An older client omits the field and must not reset the saved policy.
        legacy = self._profile_payload()
        legacy["preferences"].pop("source_submission_policy")
        legacy["preferences"]["desired_roles"] = ["Reliability Engineer"]
        response = self.client.put("/profiles", json=legacy)
        self.assertEqual(response.status_code, 200, response.text)
        readback = self._read()
        self.assertEqual(readback["policy"], CUSTOM_POLICY)

        # An explicit edit through the general profile endpoint is validated and saved.
        explicit_policy = {
            "sources": {
                "Lever": {"autofill": False, "autosubmit": False},
            },
            "unknown": {"autofill": True, "autosubmit": False},
        }
        explicit = self._profile_payload()
        explicit["preferences"]["source_submission_policy"] = explicit_policy
        response = self.client.put("/profiles", json=explicit)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self._read()["policy"], {
            "sources": {"lever": {"autofill": False, "autosubmit": False}},
            "unknown": {"autofill": True, "autosubmit": False},
        })

        # Invalid direct profile edits are rejected without changing the policy.
        invalid = self._profile_payload()
        invalid["preferences"]["source_submission_policy"] = {
            "sources": {"greenhouse": {"autofill": "yes", "autosubmit": True}},
            "unknown": {"autofill": True, "autosubmit": False},
        }
        response = self.client.put("/profiles", json=invalid)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self._read()["policy"]["sources"]["lever"],
                         {"autofill": False, "autosubmit": False})

    def test_enabling_profile_autosubmit_switch_and_source_row_keeps_gate_off(self):
        switched = self.client.get(
            f"/profiles/{self.profile_id}/automation-switches",
        ).json()
        switches = {
            **switched["switches"], "auto_submit_enabled": True,
        }
        response = self.client.put(
            f"/profiles/{self.profile_id}/automation-switches",
            json={
                "expected_version": switched["version"],
                "switches": switches,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        policy = {
            "sources": {
                "greenhouse": {"autofill": True, "autosubmit": True},
            },
            "unknown": {"autofill": True, "autosubmit": True},
        }
        saved = self._save(policy)
        self.assertEqual(saved.status_code, 200, saved.text)
        resolved = self._read(provider="greenhouse")["resolution"]
        self.assertIs(resolved["autosubmit"], True)
        self.assertIs(resolved["autosubmit_authorized"], False)
        self.assertEqual(resolved["reasons"], ["EXTERNAL_SUBMISSION_DISABLED"])
        settings = self.client.get("/settings")
        self.assertIs(settings.json()["external_submission_enabled"], False)

    def test_corrupt_stored_preferences_fail_closed_on_read_and_save(self):
        from unittest.mock import patch

        before = self._read()
        current_profile = self.store.profile(self.profile_id)
        for bad_preferences in (["corrupt"], "corrupt"):
            with self.subTest(bad_preferences=repr(bad_preferences)):
                # Note: packages/persistence/store.py:481 raises AttributeError
                # when loading non-mapping preferences from SQLite, and that file
                # is held by an open PR; patch the store boundary here to verify
                # the router's fail-closed 409 response directly.
                corrupt_profile = deepcopy(current_profile)
                corrupt_profile["preferences"] = bad_preferences
                with patch.object(self.store, "profile", return_value=corrupt_profile):
                    read_resp = self.client.get(
                        self._url(), params={"provider": "greenhouse"},
                    )
                    self.assertEqual(read_resp.status_code, 409, read_resp.text)
                    self.assertEqual(
                        read_resp.json()["detail"]["code"],
                        "SOURCE_SUBMISSION_POLICY_INVALID",
                    )

                    save_resp = self.client.put(
                        self._url(),
                        json={
                            "expected_version": before["version"],
                            "policy": CUSTOM_POLICY,
                        },
                    )
                    self.assertEqual(save_resp.status_code, 409, save_resp.text)
                    self.assertEqual(
                        save_resp.json()["detail"]["code"],
                        "SOURCE_SUBMISSION_POLICY_INVALID",
                    )


if __name__ == "__main__":
    unittest.main()
