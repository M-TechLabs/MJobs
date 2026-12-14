"""Profile-owned local form-preparation preference persistence contract."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.profile_restore import apply_profile_restore
from packages.persistence.store import Store
from services.data_export import export_profile_backup
from services.profile_restore import build_restore_plan
from tests.integration.test_spine import PROFILE


class ProfileFormPreparationPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-form-preparation-preference-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.database_url = f"sqlite:///{(self.root / 'profile.db').as_posix()}"
        self.store = self._new_store()
        self.store.bind_workspace_mode("FIXTURE")
        self.profile_id = "form-preparation-profile"
        self.store.save_profile(deepcopy(PROFILE) | {"id": self.profile_id})
        self.client = self._client(self.store)

    def _new_store(self):
        store = Store(self.database_url)
        store.migrate()
        self.addCleanup(store.engine.dispose)
        return store

    def _client(self, store):
        client = TestClient(create_app(
            store, "http://127.0.0.1:1", self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        ))
        self.addCleanup(client.close)
        return client

    def _read(self, profile_id=None, client=None):
        response = (client or self.client).get("/profiles/" + (profile_id or self.profile_id))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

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
        )} | {"facts": facts, "expected_version": profile["version"]}

    def _work_counts(self):
        with self.store.engine.connect() as connection:
            return {
                table.name: connection.execute(select(func.count()).select_from(table)).scalar_one()
                for table in (m.operations, m.job_sources, m.company_sources)
            }

    def _read_with_current_snapshot(self, profile_id):
        profile = self._read(profile_id)
        with self.store.engine.connect() as connection:
            current = connection.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == profile_id,
            )).scalar_one()
            snapshot = connection.execute(select(m.profile_versions.c.contact).where(
                m.profile_versions.c.profile_id == profile_id,
                m.profile_versions.c.version == current,
            )).scalar_one()
        self.assertEqual(profile["version"], current)
        return profile, snapshot

    def test_new_legacy_on_no_work(self):
        profile = self._read()
        self.assertIs(profile["preferences"]["form_preparation_enabled"], True)

        # Model a pre-contract durable version whose saved preferences do not
        # contain the new field; GET must project the legacy ON default without
        # silently rewriting that historical version.
        version = profile["version"]
        snapshot = deepcopy(profile)
        snapshot["preferences"].pop("form_preparation_enabled")
        with self.store.engine.begin() as connection:
            connection.execute(update(m.profile_versions).where(
                m.profile_versions.c.profile_id == self.profile_id,
                m.profile_versions.c.version == version,
            ).values(contact={
                key: snapshot[key] for key in ("name", "email", "contact", "preferences")
            }))
        with self.store.engine.connect() as connection:
            before = [dict(row) for row in connection.execute(select(m.profile_versions)).mappings()]
        work_before = self._work_counts()

        legacy = self._read()
        self.assertIs(legacy["preferences"]["form_preparation_enabled"], True)
        self.assertEqual(legacy["version"], version)
        self.assertEqual(self._read(), legacy)
        with self.store.engine.connect() as connection:
            after = [dict(row) for row in connection.execute(select(m.profile_versions)).mappings()]
        self.assertEqual(after, before)
        self.assertEqual(self._work_counts(), work_before)

    def test_off_reopen_get(self):
        before = self._read()
        payload = self._profile_payload(before)
        payload["preferences"]["form_preparation_enabled"] = False
        saved = self.client.put("/profiles", json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertNotEqual(saved.json()["version"], before["version"])
        self.assertIs(self._read()["preferences"]["form_preparation_enabled"], False)
        # A versioned full-profile update from an older client can omit this
        # preference. The stored explicit OFF must survive that round trip.
        omitted = self._profile_payload(self._read())
        omitted["preferences"].pop("form_preparation_enabled")
        omitted["name"] = "Synthetic Person Updated"
        omitted_save = self.client.put("/profiles", json=omitted)
        self.assertEqual(omitted_save.status_code, 200, omitted_save.text)
        self.assertIs(self._read()["preferences"]["form_preparation_enabled"], False)
        work_before = self._work_counts()

        self.client.close()
        self.store.engine.dispose()
        self.store = self._new_store()
        self.client = self._client(self.store)
        reopened = self._read()
        self.assertIs(reopened["preferences"]["form_preparation_enabled"], False)
        self.assertEqual(reopened["version"], omitted_save.json()["version"])
        self.assertEqual(self._work_counts(), work_before)

    def test_preference_requires_strict_boolean(self):
        before = self._read()
        payload = self._profile_payload(before)
        payload["preferences"]["form_preparation_enabled"] = 1
        work_before = self._work_counts()

        rejected = self.client.put("/profiles", json=payload)

        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(self._read(), before)
        self.assertEqual(self._work_counts(), work_before)

    def test_restore_legacy_on_off_preserved(self):
        backup = export_profile_backup(self.store, self.profile_id)
        legacy_backup = deepcopy(backup)
        legacy_version = legacy_backup["profile"]["version"]
        legacy_snapshot = next(
            row for row in legacy_backup["profile_versions"]
            if row["version"] == legacy_version
        )
        legacy_snapshot["contact"]["preferences"].pop("form_preparation_enabled")
        legacy_plan = build_restore_plan(legacy_backup, "restored-form-preparation-legacy")
        apply_profile_restore(
            self.store, legacy_plan, self.root / "legacy-restore", "legacy-restore-request",
        )
        legacy_restored, legacy_current = self._read_with_current_snapshot(
            "restored-form-preparation-legacy",
        )
        self.assertIs(legacy_restored["preferences"]["form_preparation_enabled"], True)
        self.assertIs(legacy_current["preferences"]["form_preparation_enabled"], True)

        off_backup = deepcopy(backup)
        current_version = off_backup["profile"]["version"]
        current_snapshot = next(
            row for row in off_backup["profile_versions"]
            if row["version"] == current_version
        )
        current_snapshot["contact"]["preferences"]["form_preparation_enabled"] = False
        off_plan = build_restore_plan(off_backup, "restored-form-preparation-off")
        apply_profile_restore(
            self.store, off_plan, self.root / "off-restore", "off-restore-request",
        )
        restored, snapshot = self._read_with_current_snapshot("restored-form-preparation-off")
        self.assertIs(restored["preferences"]["form_preparation_enabled"], False)
        self.assertIs(snapshot["preferences"]["form_preparation_enabled"], False)


if __name__ == "__main__":
    unittest.main()
