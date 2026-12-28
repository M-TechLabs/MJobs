"""Synthetic persistent-browser-profile restart witness for #124.

Uses a temporary loopback fixture workspace, the repository worker harness and
real headless persistent Chromium profiles. It verifies that a saved
application mode survives actual browser process stop/restart, that the named
profile selection and nonsecret metadata stay bound, and that foreign-profile,
admission and unavailable AUTO_SUBMIT refusals keep external submission OFF.
"""
import json
import os
import subprocess
import sys
import time
import unittest
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import expect
from sqlalchemy import func, select

from packages.persistence import models as m
from services.applications.browser_process import process_status, valid_identity
from services.applications.browser_profile_metadata import read_browser_profile_metadata
from services.applications.browser_profiles import browser_profile_path
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.browser.test_mock_run_controls import MockRunBrowserHarness
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs

ROOT = Path(__file__).resolve().parents[2]
WORKER = ROOT / "tests" / "fixtures" / "headless_persistent_worker.py"
AVAILABLE_MODES = [
    {"mode": "MANUAL", "available": True},
    {"mode": "ASSISTED", "available": True},
    {"mode": "REVIEW_BEFORE_SUBMIT", "available": True},
    {"mode": "AUTO_SUBMIT", "available": False,
     "reason": "EXTERNAL_SUBMISSION_DISABLED"},
]


class ApplicationAutomationModeRestartWitnessTests(MockRunBrowserHarness):
    def seed_workflow(self):
        discover(self.store, self.fixture, "fixture")
        verify_discovered_jobs(self.store)
        self.job = next(row for row in self.store.jobs("fixture")
                        if row.get("requisition") == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, self.app_id, self.fixture)

    def _mode_path(self, profile_id="fixture"):
        return f"/profiles/{profile_id}/applications/{self.app_id}/automation-mode"

    def _api(self, method, path, body=None):
        with httpx.Client(trust_env=False, timeout=15) as client:
            return client.request(method, self.origin + path, json=body)

    def _mode_projection(self):
        response = self._api("GET", self._mode_path())
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _assert_projection(self, projection, *, mode, revision):
        self.assertEqual(projection["mode"], mode)
        self.assertEqual(projection["revision"], revision)
        self.assertIs(projection["external_submission_enabled"], False)
        self.assertEqual(projection["available_modes"], AVAILABLE_MODES)

    def _queue_dry_run(self):
        endpoint = f"{self.origin}/profiles/fixture/applications/{self.app_id}/mock-run"
        button = self.panel.get_by_role("button", name="Run dry-run", exact=True)
        expect(button).to_be_enabled()
        with self.page.expect_response(
                lambda response: response.request.method == "POST"
                and response.url == endpoint) as response_info:
            button.click()
        response = response_info.value
        if response.status != 202:
            self.fail("RESTART_QUEUE_STATUS_INVALID")
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            self.fail("RESTART_QUEUE_RESPONSE_INVALID")
        operation_id = payload.get("operation_id") if isinstance(payload, dict) else None
        if not isinstance(operation_id, str) or not operation_id:
            self.fail("RESTART_OPERATION_ID_MISSING")
        return operation_id

    def _refresh_panel(self, expected_status, expected_app_state):
        refresh = self.panel.get_by_role("button", name="Refresh run status", exact=True)
        expect(refresh).to_be_enabled()
        refresh.click()
        expect(self.panel).to_contain_text(expected_status)
        expect(self.page.get_by_role(
            "status", name="Application state", exact=True)).to_have_text(expected_app_state)

    def _run_worker(self, operation_id, *, profile_label, sequence):
        receipt_path = self.root / f"browser-restart-worker-{sequence}.json"
        config_path = self.root / f"browser-restart-config-{sequence}.json"
        config_path.write_text(json.dumps({
            "operation_id": operation_id,
            "receipt_path": str(receipt_path),
        }), encoding="utf-8")
        env = {
            **os.environ,
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.fixture,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_BROWSER_PROFILE": profile_label,
            "PYTHONUTF8": "1",
        }
        try:
            child = subprocess.run(
                [sys.executable, str(WORKER), str(config_path)],
                check=False, cwd=ROOT, env=env, capture_output=True,
                text=True, timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            self.fail("HEADLESS_PERSISTENT_WORKER_UNAVAILABLE")
        if child.returncode != 0:
            self.fail("HEADLESS_PERSISTENT_WORKER_FAILED " + (child.stderr or "")[-1200:])
        if not receipt_path.is_file():
            self.fail("HEADLESS_PERSISTENT_WORKER_RECEIPT_MISSING")
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not isinstance(receipt.get("result"), dict):
            self.fail("HEADLESS_PERSISTENT_WORKER_RESULT_INVALID")
        return receipt

    def _assert_browser_exited(self, identity):
        self.assertTrue(valid_identity(identity), "BROWSER_IDENTITY_INVALID")
        deadline = time.monotonic() + 10
        status = process_status(identity)
        while status == "LIVE" and time.monotonic() < deadline:
            time.sleep(0.1)
            status = process_status(identity)
        self.assertEqual(status, "EXITED", "PERSISTENT_BROWSER_NOT_STOPPED")

    def _assert_single_persistent_launch(self, worker_receipt, expected_profile):
        launches = worker_receipt.get("launches")
        self.assertEqual(len(launches), 1, "EXPECTED_ONE_PERSISTENT_BROWSER_LAUNCH")
        launch = launches[0]
        self.assertEqual(launch.get("kind"), "persistent")
        self.assertIs(launch.get("headless"), True)
        self.assertEqual(launch.get("status_at_launch"), "LIVE")
        identity = launch["identity"]
        self.assertTrue(valid_identity(identity), "BROWSER_IDENTITY_INVALID")
        expected = sha256(os.path.normcase(str(expected_profile.resolve())).encode()).hexdigest()
        self.assertEqual(identity["profile_sha256"], expected)
        return identity

    def _open_fresh_ui_and_assert_mode(self, expected_mode):
        self.close_browser_ui()
        self.open_browser_ui()
        self.open_initial_view()
        preference = self.page.get_by_role(
            "region", name="Application automation preference", exact=True)
        expect(preference).to_be_visible()
        expect(preference.get_by_label(
            "Preferred application mode", exact=True)).to_have_value(expected_mode)
        expect(preference.locator("option[value='AUTO_SUBMIT']")).to_be_disabled()
        expect(self.page.locator(".persistent-safety")).to_contain_text("External submission OFF")

    def test_persistent_named_profile_mode_survives_actual_browser_restart(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("FIXTURE_ORIGIN_NOT_LOOPBACK")
        self.store.save_profile({
            **PROFILE,
            "id": "other-profile",
            "name": "Other synthetic applicant",
            "email": "other@example.invalid",
        })
        application_root = (self.root / self.app_id).resolve()
        mode_path = self._mode_path()
        run_path = f"/profiles/fixture/applications/{self.app_id}/mock-run"
        attempts_before = self.store.count("application_attempts")

        preference = self.page.get_by_role(
            "region", name="Application automation preference", exact=True)
        expect(preference).to_be_visible()
        mode = preference.get_by_label("Preferred application mode", exact=True)
        expect(mode).to_have_value("")
        expect(preference).to_contain_text("No automation mode preference is saved.")
        expect(mode.locator("option[value='AUTO_SUBMIT']")).to_be_disabled()
        expect(self.page.locator(".persistent-safety")).to_contain_text("External submission OFF")
        initial = self._mode_projection()
        self.assertIsNone(initial["mode"])
        self.assertEqual(initial["revision"], 0)
        self.assertIs(initial["external_submission_enabled"], False)
        self.assertEqual(initial["available_modes"], AVAILABLE_MODES)

        mode.select_option("ASSISTED")
        save = preference.get_by_role("button", name="Save preference", exact=True)
        expect(save).to_be_enabled()
        with self.page.expect_response(
                lambda response: response.request.method == "PUT"
                and urlsplit(response.url).path == mode_path) as saved:
            save.click()
        self.assertEqual(saved.value.status, 200, saved.value.text())
        receipt = saved.value.json()
        self.assertEqual(receipt["mode"], "ASSISTED")
        self.assertEqual(receipt["revision"], 1)
        self.assertIs(receipt["replayed"], False)
        self.assertIs(receipt["external_submission_enabled"], False)
        self.assertEqual(receipt["available_modes"], AVAILABLE_MODES)
        expect(preference).to_contain_text("Preference saved.")
        self._assert_projection(self._mode_projection(), mode="ASSISTED", revision=1)

        first_operation = self._queue_dry_run()
        worker_one = self._run_worker(first_operation, profile_label="review", sequence=1)
        self.assertEqual(worker_one["result"]["status"], "COMPLETED", worker_one["result"])
        selection_path = application_root / "browser-profile-selection.json"
        self.assertEqual(
            json.loads(selection_path.read_text(encoding="utf-8")),
            {"schema_version": 1, "name": "review"},
        )
        profile = browser_profile_path(application_root, initialize=False)
        self.assertEqual(profile, application_root / "browser-profile" / "review")
        identity_one = self._assert_single_persistent_launch(worker_one, profile)
        self._assert_browser_exited(identity_one)
        self._refresh_panel("COMPLETED", "DRY_RUN_COMPLETE")
        metadata_one = read_browser_profile_metadata(
            application_root, profile, provider="mock-ats", site=self.fixture)
        self.assertIsNotNone(metadata_one)
        self.assertEqual(metadata_one["profile_name"], "review")
        self.assertEqual(metadata_one["status"], "AUTHENTICATION_UNKNOWN")
        self.assertIsNone(metadata_one["likely_authenticated"])
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})
        self.assertEqual(self.store.count("application_attempts"), attempts_before + 1)
        self.assertTrue(metadata_one["created_at"].endswith("Z"))
        self.assertTrue(metadata_one["last_used"].endswith("Z"))

        foreign_path = self._mode_path("other-profile")
        foreign_get = self._api("GET", foreign_path)
        self.assertEqual(foreign_get.status_code, 404, foreign_get.text)
        self.assertEqual(foreign_get.json()["detail"]["code"], "APPLICATION_NOT_FOUND")
        foreign_put = self._api("PUT", foreign_path, {
            "mode": "ASSISTED", "expected_revision": 0,
            "request_id": "foreign-mode-attempt",
        })
        self.assertEqual(foreign_put.status_code, 404, foreign_put.text)
        self.assertEqual(foreign_put.json()["detail"]["code"], "APPLICATION_NOT_FOUND")

        unavailable = self._api("PUT", mode_path, {
            "mode": "AUTO_SUBMIT", "expected_revision": 1,
            "request_id": "auto-submit-disabled",
        })
        self.assertEqual(unavailable.status_code, 409, unavailable.text)
        self.assertEqual(
            unavailable.json()["detail"]["code"],
            "AUTO_SUBMIT_UNAVAILABLE_EXTERNAL_SUBMISSION_DISABLED",
        )
        self._assert_projection(self._mode_projection(), mode="ASSISTED", revision=1)
        refused_submit = self._api("POST", run_path, {
            "submit": True, "request_id": "assisted-submit-refused",
        })
        self.assertEqual(refused_submit.status_code, 409, refused_submit.text)
        self.assertEqual(
            refused_submit.json()["detail"]["code"],
            "APPLICATION_AUTOMATION_MODE_ASSISTED_NO_SUBMIT",
        )
        self._assert_projection(self._mode_projection(), mode="ASSISTED", revision=1)

        self._open_fresh_ui_and_assert_mode("ASSISTED")
        second_operation = self._queue_dry_run()
        self.assertNotEqual(second_operation, first_operation)
        worker_two = self._run_worker(second_operation, profile_label="default", sequence=2)
        self.assertEqual(worker_two["result"]["status"], "COMPLETED", worker_two["result"])
        identity_two = self._assert_single_persistent_launch(worker_two, profile)
        self.assertNotEqual(identity_two, identity_one, "PERSISTENT_BROWSER_NOT_RESTARTED")
        self._assert_browser_exited(identity_two)
        self._refresh_panel("COMPLETED", "DRY_RUN_COMPLETE")
        self.assertEqual(
            json.loads(selection_path.read_text(encoding="utf-8")),
            {"schema_version": 1, "name": "review"},
        )
        self.assertEqual(
            browser_profile_path(application_root, initialize=False), profile)
        metadata_two = read_browser_profile_metadata(
            application_root, profile, provider="mock-ats", site=self.fixture)
        self.assertIsNotNone(metadata_two)
        self.assertEqual(metadata_two["profile_id"], metadata_one["profile_id"])
        self.assertEqual(metadata_two["created_at"], metadata_one["created_at"])
        self.assertGreater(metadata_two["last_used"], metadata_one["last_used"])
        self.assertEqual(metadata_two["profile_name"], "review")
        self.assertEqual(self.counts(), {"review": 2, "submit": 0})
        self.assertEqual(self.store.count("application_attempts"), attempts_before + 2)
        self._assert_projection(self._mode_projection(), mode="ASSISTED", revision=1)
        self._open_fresh_ui_and_assert_mode("ASSISTED")

        third_operation = self._queue_dry_run()
        self.assertNotEqual(third_operation, second_operation)
        manual = self._api("PUT", mode_path, {
            "mode": "MANUAL", "expected_revision": 1,
            "request_id": "choose-manual-after-restart",
        })
        self.assertEqual(manual.status_code, 200, manual.text)
        manual_receipt = manual.json()
        self.assertEqual(
            (manual_receipt["mode"], manual_receipt["revision"]), ("MANUAL", 2))
        self.assertIs(manual_receipt["external_submission_enabled"], False)
        worker_three = self._run_worker(third_operation, profile_label="default", sequence=3)
        self.assertEqual(worker_three["result"]["status"], "BLOCKED", worker_three["result"])
        self.assertEqual(
            worker_three["result"]["error_category"],
            "APPLICATION_AUTOMATION_MODE_MANUAL",
        )
        self.assertEqual(worker_three["launches"], [], "BROWSER_STARTED_FOR_MANUAL_MODE")
        self._refresh_panel("BLOCKED", "DRY_RUN_COMPLETE")
        self.assertEqual(self.counts(), {"review": 2, "submit": 0})
        for body, label in (
                ({"submit": False, "request_id": "manual-dry-refused"}, "dry-run"),
                ({"submit": True, "request_id": "manual-submit-refused"}, "submission")):
            refused = self._api("POST", run_path, body)
            self.assertEqual(refused.status_code, 409, f"{label}: {refused.text}")
            self.assertEqual(
                refused.json()["detail"]["code"], "APPLICATION_AUTOMATION_MODE_MANUAL")

        self._assert_projection(self._mode_projection(), mode="MANUAL", revision=2)
        self._open_fresh_ui_and_assert_mode("MANUAL")
        with self.store.engine.connect() as connection:
            rows = connection.execute(select(m.application_automation_mode_changes).where(
                m.application_automation_mode_changes.c.profile_id == "fixture",
                m.application_automation_mode_changes.c.application_id == self.app_id,
            ).order_by(
                m.application_automation_mode_changes.c.revision
            )).mappings().all()
            self.assertEqual(
                [(row["mode"], row["expected_revision"], row["revision"]) for row in rows],
                [("ASSISTED", 0, 1), ("MANUAL", 1, 2)],
            )
            foreign_rows = connection.execute(select(func.count()).select_from(
                m.application_automation_mode_changes).where(
                m.application_automation_mode_changes.c.profile_id == "other-profile",
            )).scalar_one()
            self.assertEqual(foreign_rows, 0)
        self.assertEqual(self.counts(), {"review": 2, "submit": 0})
        self.assertEqual(self.external, [])
        self.assertEqual(self.store.application(self.app_id)["state"], "DRY_RUN_COMPLETE")
        self.assertEqual(self.store.count("application_attempts"), attempts_before + 2)
        self.assertEqual(len(self.posts), 3)
        self.assertTrue(all(
            isinstance(row, dict) and row.get("submit") is False for row in self.posts))


if __name__ == "__main__":
    unittest.main()
