"""Typed company-search preference intent and restore safety; no provider calls."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.profile_restore import ProfileRestoreConflict, apply_profile_restore
from packages.persistence.store import Store
from services.data_export import export_profile_backup
from services.profile_restore import build_restore_plan


class CompanySearchConsentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="company-search-consent-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'profile.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("PERSONAL")
        self.profile_id = "synthetic-search-consent"
        self.store.save_profile({
            "id": self.profile_id, "name": "Synthetic Person",
            "email": "person@example.test", "facts": [], "answers": [],
        })
        self.client = TestClient(create_app(
            self.store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="PERSONAL",
        ))
        self.addCleanup(self.client.close)

    def read(self, profile_id=None):
        response = self.client.get("/profiles/" + (profile_id or self.profile_id))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def payload(self, profile):
        return {
            **{key: deepcopy(profile[key]) for key in (
                "id", "name", "email", "contact", "preferences", "facts", "answers",
            )},
            "expected_version": profile["version"],
        }

    def save_response(self, payload):
        response = self.client.put("/profiles", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        current = self.read(payload["id"])
        self.assertEqual(response.json()["version"], current["version"])
        return current

    @staticmethod
    def intent(status, revision=None):
        if status == "REVOKED":
            return {"schema_version": 1, "status": status,
                    "provider_id": None, "config_revision": None}
        return {"schema_version": 1, "status": status,
                "provider_id": "a" * 32, "config_revision": revision or "b" * 64}

    @staticmethod
    def approval(profile):
        return profile["preferences"]["company_discovery"]["company_search_approval"]

    def test_no_intent_revocation_and_put_omission_remain_distinct(self):
        initial = self.read()
        self.assertIsNone(self.approval(initial))

        revoked_payload = self.payload(initial)
        revoked_payload["preferences"]["company_discovery"]["company_search_approval"] = self.intent("REVOKED")
        revoked = self.save_response(revoked_payload)
        self.assertEqual(self.approval(revoked), self.intent("REVOKED"))

        # Omitting the whole preferences object follows the existing PUT merge
        # semantics and preserves its value; no consent is inferred by GET.
        omitted = self.payload(revoked)
        omitted.pop("preferences")
        omitted["name"] = "Synthetic Updated"
        still_revoked = self.save_response(omitted)
        self.assertEqual(self.approval(still_revoked), self.intent("REVOKED"))

        # Supplying preferences with typed None is the normalized no-intent
        # state, distinct from explicit revocation.
        no_intent = self.payload(still_revoked)
        no_intent["preferences"]["company_discovery"]["company_search_approval"] = None
        cleared = self.save_response(no_intent)
        self.assertIsNone(self.approval(cleared))
        self.assertNotIn("profile_version", self.approval(revoked) or {})

    def test_approval_is_versioned_by_existing_profile_save_and_stale_write_fails(self):
        before = self.read()
        stale = self.payload(before)
        approval_payload = self.payload(before)
        approval_payload["preferences"]["company_discovery"]["company_search_approval"] = self.intent("APPROVED")
        approved = self.save_response(approval_payload)
        self.assertNotEqual(approved["version"], before["version"])
        self.assertEqual(self.approval(approved), self.intent("APPROVED"))
        self.assertNotIn("profile_version", self.approval(approved))
        self.assertEqual(self.store.profile(self.profile_id)["version"], approved["version"])

        stale["name"] = "Stale Update"
        stale_response = self.client.put("/profiles", json=stale)
        self.assertEqual(stale_response.status_code, 409, stale_response.text)
        self.assertEqual(self.read(), approved)

    def test_submitted_partial_preferences_follow_existing_nested_default_semantics(self):
        initial = self.read()
        approval_payload = self.payload(initial)
        approval_payload["preferences"]["company_discovery"]["company_search_approval"] = self.intent("APPROVED")
        approved = self.save_response(approval_payload)

        partial = self.payload(approved)
        partial["preferences"] = {"desired_roles": ["Synthetic Analyst"]}
        updated = self.save_response(partial)
        self.assertIsNone(self.approval(updated))
        self.assertNotEqual(updated["version"], approved["version"])

    def test_config_revision_change_requires_a_new_versioned_intent(self):
        initial = self.read()
        first_revision = "1" * 64
        first_payload = self.payload(initial)
        first_payload["preferences"]["company_discovery"]["company_search_approval"] = self.intent(
            "APPROVED", first_revision,
        )
        first = self.save_response(first_payload)

        changed_payload = self.payload(first)
        second_revision = "2" * 64
        changed_payload["preferences"]["company_discovery"]["company_search_approval"] = self.intent(
            "APPROVED", second_revision,
        )
        changed = self.save_response(changed_payload)
        self.assertNotEqual(first["version"], changed["version"])
        self.assertEqual(self.approval(changed)["config_revision"], second_revision)

    def test_approval_rejects_unbound_or_configuration_bearing_values(self):
        initial = self.read()
        malformed = (
            {"schema_version": 1, "status": "APPROVED", "provider_id": "http://example.test",
             "config_revision": "b" * 64},
            {"schema_version": 1, "status": "APPROVED", "provider_id": "a" * 32,
             "config_revision": "not-a-revision"},
            {**self.intent("APPROVED"), "endpoint": "https://example.test/search"},
            {**self.intent("APPROVED"), "credential": "synthetic-secret"},
            {"schema_version": 1, "status": "REVOKED", "provider_id": "a" * 32,
             "config_revision": None},
        )
        for intent in malformed:
            with self.subTest(intent_keys=tuple(sorted(intent))):
                payload = self.payload(initial)
                payload["preferences"]["company_discovery"]["company_search_approval"] = intent
                response = self.client.put("/profiles", json=payload)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.read(), initial)

    def test_restore_strips_current_and_historical_intent_at_input_and_write(self):
        initial = self.read()
        payload = self.payload(initial)
        payload["preferences"]["company_discovery"]["company_search_approval"] = self.intent("APPROVED")
        approved = self.save_response(payload)
        backup = export_profile_backup(self.store, self.profile_id, output_dir=self.root)

        # Keep one genuine pre-field snapshot and place a copied approval-like
        # value in the other version to verify both compatibility and stripping.
        legacy_snapshot_seen = False
        for row in backup.get("profile_versions", []):
            contact = row.get("contact") or {}
            preferences = contact.get("preferences")
            if isinstance(preferences, dict):
                discovery = preferences.setdefault("company_discovery", {})
                if row.get("version") != approved["version"]:
                    discovery.pop("company_search_approval", None)
                    legacy_snapshot_seen = True
                else:
                    discovery["company_search_approval"] = self.intent("APPROVED", "c" * 64)
        self.assertTrue(legacy_snapshot_seen)
        plan = build_restore_plan(backup, "synthetic-restored-search-consent")
        self.assertIsNone(plan["profile"]["preferences"]["company_discovery"]["company_search_approval"])
        for row in plan["history"]["profile_versions"]:
            preferences = row["contact"]["preferences"]
            self.assertIsNone(preferences["company_discovery"]["company_search_approval"])

        # Defense in depth: a caller-supplied plan cannot restore current or
        # historical approval intent past the persistence validator.
        plan["profile"]["preferences"]["company_discovery"]["company_search_approval"] = self.intent("APPROVED")
        for row in plan["history"]["profile_versions"]:
            row["contact"]["preferences"]["company_discovery"]["company_search_approval"] = self.intent("APPROVED")
        request_id = "synthetic-search-restore"
        receipt = apply_profile_restore(self.store, plan, self.root / "restored-files", request_id)
        restored = self.read(receipt["profile_id"])
        self.assertIsNone(self.approval(restored))
        with self.store.engine.connect() as connection:
            snapshots = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == receipt["profile_id"],
            )).scalars().all()
        self.assertGreaterEqual(len(snapshots), 2)
        for snapshot in snapshots:
            self.assertIsNone(snapshot["preferences"]["company_discovery"]["company_search_approval"])

        # Replaying the same request and fingerprint must return its durable
        # receipt without inserting another profile or version snapshot.
        replay = apply_profile_restore(self.store, plan, self.root / "restored-files", request_id)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["profile_id"], receipt["profile_id"])
        self.assertEqual(replay["request_id"], receipt["request_id"])
        with self.store.engine.connect() as connection:
            replayed_snapshots = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == receipt["profile_id"],
            )).scalars().all()
            profile_ids = connection.execute(select(m.profiles.c.id).where(
                m.profiles.c.id == receipt["profile_id"],
            )).scalars().all()
        self.assertEqual(len(replayed_snapshots), len(snapshots))
        self.assertEqual(profile_ids, [receipt["profile_id"]])
        for snapshot in replayed_snapshots:
            self.assertIsNone(snapshot["preferences"]["company_discovery"]["company_search_approval"])

        changed_backup = deepcopy(backup)
        changed_name = "Changed Synthetic Source"
        changed_backup["profile"]["name"] = changed_name
        current_version = changed_backup["profile"]["version"]
        current_snapshots = [row for row in changed_backup["profile_versions"]
                             if row.get("version") == current_version]
        self.assertEqual(len(current_snapshots), 1)
        current_snapshots[0]["contact"]["name"] = changed_name
        changed_plan = build_restore_plan(changed_backup, "synthetic-restored-search-consent")
        self.assertNotEqual(changed_plan["fingerprint"], plan["fingerprint"])
        with self.assertRaises(ProfileRestoreConflict):
            apply_profile_restore(self.store, changed_plan, self.root / "restored-files", request_id)
        self.assertEqual(self.read()["version"], approved["version"])


if __name__ == "__main__":
    unittest.main()
