"""Synthetic local proof of private browser profile readmission and refusal."""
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
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews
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
        verify_discovered_jobs(self.store)
        self.job = next(row for row in self.store.jobs("fixture")
                        if row.get("requisition") == "B")
        self.app_id = prepare(self.store, self.job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, self.app_id, self.fixture)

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

    def _execute_owned_dry_run(self, operation_id, *, expected_status="COMPLETED",
                                expected_app_state="DRY_RUN_COMPLETE"):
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
        if not isinstance(result, dict) or result.get("status") != expected_status:
            self.fail("OWNED_DRY_RUN_STATUS_UNEXPECTED")
        refresh = self.panel.get_by_role("button", name="Refresh run status", exact=True)
        expect(refresh).to_be_enabled()
        refresh.click()
        expect(self.panel).to_contain_text(expected_status)
        expect(self.page.get_by_role("status", name="Application state", exact=True)).to_have_text(
            expected_app_state)
        return result

    def _api_json(self, path):
        response = self.context.request.get(self.origin + path)
        try:
            self.assertEqual(response.status, 200, response.text())
            return response.json()
        finally:
            response.dispose()

    def _assert_sanitized_refusal_boundary(self, application_root, unsafe_path, *surfaces):
        forbidden = {
            str(self.root),
            self.root.resolve().as_posix(),
            self.root.name,
            str(application_root),
            application_root.as_posix(),
            str(unsafe_path),
            unsafe_path.as_posix(),
            "DOCUMENT_STORAGE_NOT_PRIVATE",
            PROFILE["email"],
            PROFILE["name"],
            *(row["text"] for row in PROFILE["answers"] if len(row["text"]) > 4),
        }
        for surface in surfaces:
            serialized = surface if isinstance(surface, str) else json.dumps(surface, sort_keys=True)
            for token in forbidden:
                self.assertNotIn(token, serialized)

    def _assert_blocked_readbacks(self, operation_id, request_id, *, expected_app_state,
                                  expected_attempts, application_root, unsafe_path, worker_result):
        self.assertEqual(worker_result.get("error_category"), "BROWSER_PROFILE_UNSAFE")
        self.assertEqual(
            worker_result.get("failure"),
            {"code": "BROWSER_PROFILE_UNSAFE", "category": None},
        )
        expect(self.panel).to_contain_text("BROWSER_PROFILE_UNSAFE")

        operation_view = self._api_json(f"/operations/{operation_id}")
        self.assertEqual(operation_view["id"], operation_id)
        self.assertEqual(operation_view["state"], "BLOCKED")
        self.assertEqual(operation_view["error"], "BROWSER_PROFILE_UNSAFE")
        self.assertIsNone(operation_view["error_category"])
        self.assertEqual(operation_view["attempt_count"], 1)
        self.assertEqual(operation_view["retry_count"], 0)
        self.assertIsNone(operation_view["lease_expires_at"])
        self.assertIsNone(operation_view["next_attempt_at"])

        application_path = f"/profiles/fixture/applications/{self.app_id}"
        receipt = self._api_json(f"{application_path}/mock-runs/{request_id}")
        self.assertEqual(receipt["operation_id"], operation_id)
        self.assertEqual(receipt["state"], "BLOCKED")
        self.assertEqual(receipt["error_code"], "BROWSER_PROFILE_UNSAFE")

        history_view = self._api_json(f"{application_path}/attempt-history")
        self.assertEqual(len(history_view["attempts"]), expected_attempts)
        latest_attempt = history_view["attempts"][0]
        self.assertEqual(latest_attempt["state"], "FAILED")
        self.assertEqual(latest_attempt["error_code"], "BROWSER_PROFILE_UNSAFE")
        self.assertEqual(latest_attempt["steps"], [])
        self.assertIsNone(latest_attempt["current_step"])

        application_view = self._api_json(application_path)
        self.assertEqual(application_view["state"], expected_app_state)
        self.assertEqual(self.store.application(self.app_id)["state"], expected_app_state)

        stored_history = read_attempt_history(self.store, "fixture", self.app_id)["attempts"]
        self.assertEqual(len(stored_history), expected_attempts)
        self.assertEqual(stored_history[0]["state"], "FAILED")
        self.assertEqual(stored_history[0]["error_code"], "BROWSER_PROFILE_UNSAFE")
        self.assertEqual(stored_history[0]["steps"], [])

        self._assert_sanitized_refusal_boundary(
            application_root,
            unsafe_path,
            worker_result,
            operation_view,
            receipt,
            history_view,
            self.panel.inner_text(),
        )

    def test_owned_dry_run_reuses_exact_private_profile_after_normal_close(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("FIXTURE_ORIGIN_NOT_LOOPBACK")
        first_operation = self._queue_dry_run()
        self._execute_owned_dry_run(first_operation)

        first_posts = [row for row in self.posts if isinstance(row, dict)]
        if len(first_posts) != 1 or first_posts[0].get("submit") is not False:
            self.fail("FIRST_DRY_RUN_SUBMIT_GUARD_FAILED")
        if self.counts().get("submit") != 0:
            self.fail("FIRST_DRY_RUN_FIXTURE_SUBMIT_COUNT_NONZERO")
        first_history = read_attempt_history(self.store, "fixture", self.app_id)["attempts"]
        if (len(first_history) != 1
                or first_history[0].get("state") != "DRY_RUN_COMPLETE"):
            self.fail("FIRST_DRY_RUN_ATTEMPT_NOT_COMPLETE")
        if self.external:
            self.fail("FIRST_DRY_RUN_EXTERNAL_REQUEST")

        application_root = (self.root / self.app_id).resolve()
        try:
            profile_path = browser_profile_path(application_root, initialize=False)
        except (OSError, ValueError):
            self.fail("READ_ONLY_PROFILE_READMISSION_REJECTED")
        if (not application_root.is_absolute()
                or not profile_path.is_absolute()
                or not profile_path.is_dir()
                or application_root not in profile_path.parents):
            self.fail("READ_ONLY_PROFILE_PATH_INVALID")

        start_new = self.panel.get_by_role(
            "button", name="Start a new reviewed run", exact=True)
        expect(start_new).to_be_enabled()
        start_new.click()
        second_operation = self._queue_dry_run()
        if second_operation == first_operation:
            self.fail("SECOND_DRY_RUN_OPERATION_NOT_FRESH")
        self._execute_owned_dry_run(second_operation)

        posts = [row for row in self.posts if isinstance(row, dict)]
        if (len(posts) != 2
                or any(row.get("submit") is not False for row in posts)):
            self.fail("SECOND_DRY_RUN_SUBMIT_GUARD_FAILED")
        if self.counts().get("submit") != 0:
            self.fail("SECOND_DRY_RUN_FIXTURE_SUBMIT_COUNT_NONZERO")
        history = read_attempt_history(self.store, "fixture", self.app_id)["attempts"]
        if len(history) != 2 or history[0].get("state") != "DRY_RUN_COMPLETE":
            self.fail("SECOND_DRY_RUN_ATTEMPT_NOT_COMPLETE")
        steps = history[0].get("steps")
        if not isinstance(steps, list) or "NAVIGATE:COMPLETED" not in steps:
            self.fail("SECOND_DRY_RUN_NAVIGATE_NOT_COMPLETED")
        try:
            readmitted_profile_path = browser_profile_path(
                application_root, initialize=False)
        except (OSError, ValueError):
            self.fail("SECOND_READ_ONLY_PROFILE_READMISSION_REJECTED")
        if readmitted_profile_path != profile_path:
            self.fail("READMITTED_PROFILE_SELECTION_CHANGED")
        if self.external:
            self.fail("EXTERNAL_REQUEST_BLOCKED_BY_FIXTURE_ROUTE")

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
        result = self._execute_owned_dry_run(
            operation_id,
            expected_status="BLOCKED",
            expected_app_state="PREPARED",
        )

        self.assertEqual(len(self.posts), 1)
        self.assertIs(self.posts[0].get("submit"), False)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.external, [])
        self.assertEqual(sentinel.read_bytes(), b"synthetic-private-session-fixture")
        self.assertFalse((application_root / "browser-profile-selection.json").exists())
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(unsafe_profile.stat().st_mode), 0o755)
        self._assert_blocked_readbacks(
            operation_id,
            request_id,
            expected_app_state="PREPARED",
            expected_attempts=1,
            application_root=application_root,
            unsafe_path=unsafe_profile,
            worker_result=result,
        )

    def test_second_run_refuses_unsafe_cookie_entry_after_first_dry_run(self):
        if urlsplit(self.fixture).hostname != "127.0.0.1":
            self.fail("FIXTURE_ORIGIN_NOT_LOOPBACK")
        first_operation = self._queue_dry_run()
        self._execute_owned_dry_run(first_operation)
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})
        self.assertEqual(self.external, [])

        application_root = (self.root / self.app_id).resolve()
        selection = json.loads(
            (application_root / "browser-profile-selection.json").read_text(encoding="utf-8")
        )
        profile_name = selection["name"]
        profile_path = (
            application_root / "browser-profile"
            if profile_name == "default"
            else application_root / "browser-profile" / profile_name
        )
        if os.name == "nt":
            unsafe_target = profile_path / "Default" / "Cookies"
            if unsafe_target.exists():
                unsafe_target = profile_path / "Default" / "Network" / "Cookies-journal"
            unsafe_target.parent.mkdir(parents=True, exist_ok=True)
            unsafe_target.mkdir(exist_ok=False)
        else:
            unsafe_target = profile_path
            unsafe_target.chmod(0o755)

        start_new = self.panel.get_by_role(
            "button", name="Start a new reviewed run", exact=True)
        expect(start_new).to_be_enabled()
        start_new.click()
        second_operation = self._queue_dry_run()
        self.assertNotEqual(second_operation, first_operation)
        request_id = self.posts[1]["request_id"]
        result = self._execute_owned_dry_run(
            second_operation,
            expected_status="BLOCKED",
            expected_app_state="DRY_RUN_COMPLETE",
        )

        self.assertEqual(len(self.posts), 2)
        self.assertTrue(all(row.get("submit") is False for row in self.posts))
        self.assertEqual(self.counts(), {"review": 1, "submit": 0})
        self.assertEqual(self.external, [])
        self._assert_blocked_readbacks(
            second_operation,
            request_id,
            expected_app_state="DRY_RUN_COMPLETE",
            expected_attempts=2,
            application_root=application_root,
            unsafe_path=unsafe_target,
            worker_result=result,
        )
        history = read_attempt_history(self.store, "fixture", self.app_id)["attempts"]
        self.assertEqual(history[1]["state"], "DRY_RUN_COMPLETE")


if __name__ == "__main__":
    unittest.main()
