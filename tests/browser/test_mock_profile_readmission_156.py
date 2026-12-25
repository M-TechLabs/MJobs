"""Review-always mock runs stop before private browser-profile readmission."""
from pathlib import Path
import json
import os
import stat
import subprocess
import sys
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect

from services.applications.attempt_history import read_attempt_history
from services.applications.browser_profiles import browser_profile_path
from services.applications.preflight import latest_preflight
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.browser.test_mock_run_controls import MockRunBrowserHarness
from tests.integration.private_storage_fixture import _create_windows_directory
from tests.integration.test_spine import PROFILE
import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class MockProfileReadmissionBrowserTests(MockRunBrowserHarness):
    """Use the ordinary fixture UI/API/worker path, with submission disabled."""

    def seed_workflow(self):
        discover(self.store, self.fixture, "fixture")
        self.job = next(row for row in self.store.jobs("fixture")
                        if row.get("requisition") == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)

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
            self.fail("READMISSION_QUEUE_STATUS_INVALID")
        try:
            payload = response.json()
        except Exception:
            self.fail("READMISSION_QUEUE_RESPONSE_INVALID")
        operation_id = payload.get("operation_id") if isinstance(payload, dict) else None
        if not isinstance(operation_id, str) or not operation_id:
            self.fail("READMISSION_OPERATION_ID_MISSING")
        return operation_id

    def _execute_review_blocked(self, operation_id):
        env = {
            **os.environ,
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.fixture,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "PYTHONUTF8": "1",
        }
        code = (
            "import json,sys;from workers.tasks import execute_operation;"
            "print(json.dumps(execute_operation(sys.argv[1])))"
        )
        try:
            child = subprocess.run(
                [sys.executable, "-c", code, operation_id],
                cwd=Path(__file__).resolve().parents[2], env=env,
                capture_output=True, text=True, timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired):
            self.fail("OWNED_DRY_RUN_WORKER_UNAVAILABLE")
        if child.returncode != 0:
            self.fail("OWNED_DRY_RUN_WORKER_FAILED")
        try:
            result = json.loads(child.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            self.fail("OWNED_DRY_RUN_RESULT_INVALID")
        if not isinstance(result, dict) or result.get("status") != "BLOCKED":
            self.fail("OWNED_DRY_RUN_STATUS_UNEXPECTED")
        refresh = self.panel.get_by_role("button", name="Refresh run status", exact=True)
        expect(refresh).to_be_enabled()
        refresh.click()
        expect(self.panel).to_contain_text("BLOCKED")
        expect(self.page.get_by_role("status", name="Application state", exact=True)).to_have_text(
            "REVIEW_REQUIRED")
        return result

    def _api_json(self, path):
        response = self.context.request.get(self.origin + path)
        try:
            self.assertEqual(response.status, 200, response.text())
            return response.json()
        finally:
            response.dispose()

    def _assert_review_gate(self, operation_id):
        application_view = self._api_json(f"/profiles/fixture/applications/{self.app_id}")
        self.assertEqual(application_view["state"], "REVIEW_REQUIRED")
        self.assertEqual(application_view["question_preflight"]["result"], "UNKNOWN")
        self.assertEqual(application_view["question_preflight"]["reason"],
                         "ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertTrue(application_view["question_preflight"]["answer_review"][0]["review_required"])
        operation_view = self._api_json(f"/operations/{operation_id}")
        self.assertEqual(operation_view["state"], "BLOCKED")
        self.assertEqual(operation_view["error"], "REVIEW_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), 0)
        stored = self.store.application(self.app_id)
        self.assertEqual(stored["state"], "REVIEW_REQUIRED")
        self.assertIsNone(stored["confirmation"])
        self.assertEqual(read_attempt_history(self.store, "fixture", self.app_id)["attempts"], [])
        self.assertFalse((self.root / self.app_id / "browser-profile-selection.json").exists())

    def test_owned_dry_run_reuses_exact_private_profile_after_normal_close(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("FIXTURE_ORIGIN_NOT_LOOPBACK")
        first_operation = self._queue_dry_run()
        self._execute_review_blocked(first_operation)
        self._assert_review_gate(first_operation)

        first_posts = [row for row in self.posts if isinstance(row, dict)]
        if len(first_posts) != 1 or first_posts[0].get("submit") is not False:
            self.fail("FIRST_DRY_RUN_SUBMIT_GUARD_FAILED")
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.external, [])
        application_root = (self.root / self.app_id).resolve()
        # Review-always never creates a browser profile or selection record.
        if (application_root / "browser-profile").exists():
            self.fail("REVIEW_ALWAYS_CREATED_BROWSER_PROFILE")
        if (application_root / "browser-profile-selection.json").exists():
            self.fail("REVIEW_ALWAYS_CREATED_PROFILE_SELECTION")

        start_new = self.panel.get_by_role(
            "button", name="Start a new reviewed run", exact=True)
        expect(start_new).to_be_enabled()
        start_new.click()
        second_operation = self._queue_dry_run()
        if second_operation == first_operation:
            self.fail("SECOND_DRY_RUN_OPERATION_NOT_FRESH")
        self._execute_review_blocked(second_operation)
        self._assert_review_gate(second_operation)
        posts = [row for row in self.posts if isinstance(row, dict)]
        if (len(posts) != 2
                or any(row.get("submit") is not False for row in posts)):
            self.fail("SECOND_DRY_RUN_SUBMIT_GUARD_FAILED")
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.external, [])
        self.assertEqual(
            len(read_attempt_history(self.store, "fixture", self.app_id)["attempts"]), 0)

    def test_unsafe_profile_path_is_blocked_without_navigation_submit_or_leak(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("FIXTURE_ORIGIN_NOT_LOOPBACK")
        application_root = (self.root / self.app_id).resolve()
        unsafe_profile = application_root / "browser-profile"
        if os.name == "nt":
            _create_windows_directory(str(unsafe_profile), broad_users_read=True)
        else:
            unsafe_profile.mkdir(mode=0o755)
            unsafe_profile.chmod(0o755)
        sentinel = unsafe_profile / "synthetic-session-marker"
        sentinel.write_bytes(b"synthetic-private-session-fixture")

        operation_id = self._queue_dry_run()
        request_id = self.posts[0]["request_id"]
        result = self._execute_review_blocked(operation_id)
        self._assert_review_gate(operation_id)

        self.assertEqual(len(self.posts), 1)
        self.assertIs(self.posts[0].get("submit"), False)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.external, [])
        self.assertEqual(sentinel.read_bytes(), b"synthetic-private-session-fixture")
        self.assertFalse((application_root / "browser-profile-selection.json").exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(unsafe_profile.stat().st_mode), 0o755)
        receipt = self._api_json(
            f"/profiles/fixture/applications/{self.app_id}/mock-runs/{request_id}")
        self.assertEqual(receipt["operation_id"], operation_id)
        self.assertEqual(receipt["state"], "BLOCKED")
        self.assertEqual(receipt["error_code"], "REVIEW_REQUIRED")
        self.assertNotIn("BROWSER_PROFILE_UNSAFE", json.dumps(
            [result, receipt, self._api_json(f"/operations/{operation_id}"),
             self.panel.inner_text()]))
        self.assertNotIn(PROFILE["email"], json.dumps(
            [result, receipt, self._api_json(f"/operations/{operation_id}"),
             self.panel.inner_text()]))
        self.assertNotIn(PROFILE["name"], json.dumps(
            [result, receipt, self._api_json(f"/operations/{operation_id}"),
             self.panel.inner_text()]))
        for text in (row["text"] for row in PROFILE["answers"] if len(row["text"]) > 4):
            self.assertNotIn(text, json.dumps([result, receipt, self.panel.inner_text()]))

    def test_second_run_refuses_unsafe_cookie_entry_after_first_dry_run(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("FIXTURE_ORIGIN_NOT_LOOPBACK")
        first_operation = self._queue_dry_run()
        self._execute_review_blocked(first_operation)
        self._assert_review_gate(first_operation)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.external, [])

        application_root = (self.root / self.app_id).resolve()
        # No browser profile was created by the review-blocked first run.
        self.assertFalse((application_root / "browser-profile-selection.json").exists())
        profile_root = application_root / "browser-profile"
        self.assertFalse(profile_root.exists())

        start_new = self.panel.get_by_role(
            "button", name="Start a new reviewed run", exact=True)
        expect(start_new).to_be_enabled()
        start_new.click()
        second_operation = self._queue_dry_run()
        self.assertNotEqual(second_operation, first_operation)
        request_id = self.posts[1]["request_id"]
        self._execute_review_blocked(second_operation)
        self._assert_review_gate(second_operation)

        self.assertEqual(len(self.posts), 2)
        self.assertTrue(all(row.get("submit") is False for row in self.posts))
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.external, [])
        receipt = self._api_json(
            f"/profiles/fixture/applications/{self.app_id}/mock-runs/{request_id}")
        self.assertEqual(receipt["state"], "BLOCKED")
        self.assertEqual(receipt["error_code"], "REVIEW_REQUIRED")
        self.assertEqual(
            len(read_attempt_history(self.store, "fixture", self.app_id)["attempts"]), 0)
        self.assertFalse((application_root / "browser-profile-selection.json").exists())
        self.assertFalse(profile_root.exists())


if __name__ == "__main__":
    unittest.main()
