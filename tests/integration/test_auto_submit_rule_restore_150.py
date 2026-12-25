"""MJ-REQ-150: restored durable tracking evidence keeps duplicate_application true."""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.data_export import export_profile_backup
from services.documents.generate import prepare
from tests.integration import test_auto_submit_rule_api_150 as rule_support

ORIGIN = rule_support.ORIGIN


class AutoSubmitRuleRestoreTests(unittest.TestCase):
    def setUp(self):
        self.fixture = rule_support.AutoSubmitRuleApiTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.applied_job = self.fixture._application()["job_id"]
        other_job = next(
            job for job in self.fixture.store.jobs("fixture")
            if job["id"] != self.applied_job
        )
        self.saved_app_id = prepare(
            self.fixture.store, other_job["id"], "fixture", self.fixture.root)
        self.saved_job = other_job["id"]
        for application_id, status, request_id in (
                (self.fixture.application_id, "APPLIED", "restore-applied"),
                (self.saved_app_id, "SAVED", "restore-saved")):
            response = self.fixture.client.put(
                f"/profiles/fixture/applications/{application_id}/tracking/status",
                json={"status": status, "request_id": request_id})
            self.assertEqual(response.status_code, 200, response.text)
        self.backup = export_profile_backup(
            self.fixture.store, "fixture", output_dir=self.fixture.root)
        self.assertEqual(self.backup["schema_version"], 2)

    def _restore(self, backup, label):
        root = self.fixture.root / label
        root.mkdir()
        target = Store(f"sqlite:///{(root / 'r.db').as_posix()}")
        target.migrate()
        self.addCleanup(target.engine.dispose)
        target.bind_workspace_mode("FIXTURE")
        with TestClient(create_app(
                target, ORIGIN, root, operation_mode="FIXTURE")) as client:
            preview = client.post(
                "/profile-restores/preview", json={"backup": backup})
            self.assertEqual(preview.status_code, 200, preview.text)
            restored = client.post("/profile-restores", json={
                "backup": backup, "request_id": f"restore-{label}",
                "expected_fingerprint": preview.json()["fingerprint"],
                "confirmed": True,
            })
            self.assertEqual(restored.status_code, 201, restored.text)
            profile_id = restored.json()["profile_id"]
            return target, client, profile_id, preview.json()

    def _restored_apps(self, target, profile_id):
        with target.engine.connect() as connection:
            rows = connection.execute(select(
                m.applications.c.id,
                m.applications.c.state,
                m.jobs.c.requisition,
            ).select_from(m.applications.join(
                m.jobs, m.jobs.c.id == m.applications.c.job_id,
            )).where(m.applications.c.profile_id == profile_id)).mappings().all()
        source_requisitions = {
            job["id"]: job["requisition"]
            for job in self.fixture.store.jobs("fixture")
        }
        key_by_requisition = {
            source_requisitions[self.applied_job]: "applied",
            source_requisitions[self.saved_job]: "saved",
        }
        return {key_by_requisition[row["requisition"]]: dict(row)
                for row in rows
                if row["requisition"] in key_by_requisition}

    def _rule(self, client, profile_id, application_id):
        response = client.get(
            f"/profiles/{profile_id}/applications/{application_id}/auto-submit-rule")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIs(body["evaluation_only"], True)
        self.assertIs(body["submission_authorized"], False)
        return body, {item["id"]: item for item in body["criteria"]}

    def test_restored_tracking_evidence_stays_a_durable_duplicate(self):
        target, client, profile_id, _preview = self._restore(
            self.backup, "restored-v2")
        apps = self._restored_apps(target, profile_id)
        self.assertEqual(apps["applied"]["state"], "REVIEW_REQUIRED")
        self.assertEqual(apps["saved"]["state"], "REVIEW_REQUIRED")
        applied_body, applied = self._rule(
            client, profile_id, apps["applied"]["id"])
        self.assertFalse(applied_body["rule_passed"])
        self.assertIs(applied["duplicate_application"]["value"], True)
        self.assertIs(applied["duplicate_application"]["passed"], False)
        self.assertEqual(
            applied["duplicate_application"]["reason"], "RULE_FAILED")
        self.assertEqual(
            applied["source_autosubmit_enabled"]["value"], False)
        saved_body, saved = self._rule(
            client, profile_id, apps["saved"]["id"])
        self.assertIs(saved["duplicate_application"]["value"], False)
        self.assertIs(saved["duplicate_application"]["passed"], True)
        self.assertFalse(saved_body["rule_passed"])
        restored_profile = target.profile(profile_id)
        self.assertIs(
            restored_profile["preferences"]["automation_switches"]
            ["auto_submit_enabled"], False)

    def test_legacy_v1_restore_without_tracking_evidence_fails_closed(self):
        legacy = copy.deepcopy(self.backup)
        legacy["schema_version"] = 1
        legacy.pop("application_tracking")
        self.assertIn(
            "application_tracking_evidence",
            self._preview_omitted(legacy),
        )
        target, client, profile_id, _preview = self._restore(
            legacy, "restored-legacy-v1")
        apps = self._restored_apps(target, profile_id)
        self.assertEqual(
            {row["state"] for row in apps.values()},
            {"SUBMISSION_UNCONFIRMED"},
        )
        for app in apps.values():
            body, criteria = self._rule(client, profile_id, app["id"])
            self.assertFalse(body["rule_passed"])
            self.assertIs(criteria["duplicate_application"]["value"], True)
            self.assertIs(criteria["duplicate_application"]["passed"], False)

    def _preview_omitted(self, backup):
        root = self.fixture.root / "preview-legacy"
        root.mkdir()
        target = Store(f"sqlite:///{(root / 'r.db').as_posix()}")
        target.migrate()
        self.addCleanup(target.engine.dispose)
        target.bind_workspace_mode("FIXTURE")
        with TestClient(create_app(
                target, ORIGIN, root, operation_mode="FIXTURE")) as client:
            response = client.post(
                "/profile-restores/preview", json={"backup": backup})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["omitted_sections"]


if __name__ == "__main__":
    unittest.main()
