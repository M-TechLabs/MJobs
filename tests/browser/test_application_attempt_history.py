"""Real Chromium mock execution and connected durable-history acceptance."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import sync_playwright, expect
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.applications.attempt_history import (
    AttemptConflict,
    attempt_id_for_request,
    read_attempt_history,
)
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import assert_review_required_application

ROOT = Path(__file__).resolve().parents[2]

APPLICATION_STEPS = [
    "NAVIGATE", "DETECT_FORM", "UPLOAD_RESUME", "FILL_CONTACT", "FILL_LOCATION",
    "ANSWER_STANDARD", "ANSWER_CUSTOM", "VALIDATE", "SUBMIT", "VERIFY_CONFIRMATION",
]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(), "Build apps/web before browser acceptance")
class AttemptHistoryBrowserTests(unittest.TestCase):
    def test_browser_execution_replay_and_connected_history_survive_restart(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-attempt-browser-") as directory, \
                ExitStack() as cleanup, fixture_server() as fixture:
            root = Path(directory)
            url = f"sqlite:///{(root / 'test.db').as_posix()}"
            store = Store(url)
            cleanup.callback(store.engine.dispose)
            store.migrate(); store.bind_workspace_mode("FIXTURE"); store.save_profile(dict(PROFILE))
            discover(store, fixture, "fixture")
            job = store.jobs("fixture")[0]
            app_id = prepare(store, job["id"], "fixture", root)
            dry_request_id = "browser-request-1"
            dry_session = FixtureMockBrowserSession(
                operation_id=dry_request_id, application_id=app_id,
                profile_id="fixture", origin=fixture,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Review-blocked run opened a browser")):
                result = apply_mock(store, app_id, fixture, root, request_id=dry_request_id,
                                    fixture_browser_session=dry_session)
            report = assert_review_required_application(
                result, store, app_id, question_id="country",
                reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
            self.assertIs(report["answer_review"][0]["review_required"], True)
            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            self.assertEqual(result["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
            self.assertIsNone(result["confirmation"])
            self.assertEqual(store.count("application_attempts"), 0)
            history = read_attempt_history(store, "fixture", app_id)
            self.assertEqual(history["attempts"], [])
            self.assertFalse(history["external_submission_enabled"])
            self.assertEqual(httpx.get(fixture + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            self.assertEqual(httpx.get(fixture + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            reopened = Store(url)
            cleanup.callback(reopened.engine.dispose)
            self.assertEqual(read_attempt_history(reopened, "fixture", app_id), history)
            self.assertEqual(reopened.application(app_id)["state"], "REVIEW_REQUIRED")
            reopened_history = read_attempt_history(reopened, "fixture", app_id)
            self.assertEqual(reopened_history["attempts"], [])

            submit_request_id = "browser-synthetic-submit"
            submit_session = FixtureMockBrowserSession(
                operation_id=submit_request_id, application_id=app_id,
                profile_id="fixture", origin=fixture,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Review-blocked submit opened a browser")):
                submitted = apply_mock(reopened, app_id, fixture, root, submit=True,
                                       request_id=submit_request_id,
                                       fixture_browser_session=submit_session)
            submit_report = assert_review_required_application(
                submitted, reopened, app_id, question_id="country",
                reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
            self.assertIs(submit_report["answer_review"][0]["review_required"], True)
            self.assertEqual(submitted["state"], "REVIEW_REQUIRED")
            self.assertEqual(submitted["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
            self.assertIsNone(submitted["confirmation"])
            self.assertEqual(reopened.count("application_attempts"), 0)
            self.assertEqual(httpx.get(fixture + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Replay opened a browser")):
                replay = apply_mock(reopened, app_id, fixture, root, submit=True,
                                    request_id=submit_request_id,
                                    fixture_browser_session=submit_session)
            self.assertEqual(replay["state"], "REVIEW_REQUIRED")
            self.assertIsNone(replay["confirmation"])
            history = read_attempt_history(reopened, "fixture", app_id)
            self.assertEqual(history["attempts"], [])
            self.assertEqual(history["external_submission_enabled"], False)
            self.assertEqual(httpx.get(fixture + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            after = Store(url)
            cleanup.callback(after.engine.dispose)
            self.assertEqual(read_attempt_history(after, "fixture", app_id), history)
            self.assertNotIn(PROFILE["email"], repr(history))
            self.assertNotIn("PRIVATE_BROWSER_VALUE", repr(history))
            self.assertFalse(any("confirmation" in str(row) and row for row in history["attempts"]))

    def test_failed_browser_phase_is_immutable_when_user_starts_a_new_run(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-attempt-failure-") as directory, fixture_server() as fixture:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            try:
                store.migrate(); store.bind_workspace_mode("FIXTURE"); store.save_profile(dict(PROFILE))
                discover(store, fixture, "fixture")
                app_id = prepare(store, store.jobs("fixture")[0]["id"], "fixture", root)
                def fail_if_browser_fills():
                    if store.application(app_id)["state"] == "FILLING":
                        raise RuntimeError("PRIVATE_BROWSER_VALUE must not enter history")
                with patch("services.applications.mock_adapter.sync_playwright") as browser:
                    blocked = apply_mock(store, app_id, fixture, root,
                                         request_id="failed-request",
                                         check=fail_if_browser_fills)
                browser.assert_not_called()
                report = assert_review_required_application(
                    blocked, store, app_id, question_id="country",
                    reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
                self.assertIs(report["answer_review"][0]["review_required"], True)
                self.assertEqual(blocked["state"], "REVIEW_REQUIRED")
                self.assertIsNone(blocked["confirmation"])
                history = read_attempt_history(store, "fixture", app_id)
                self.assertEqual(history["attempts"], [])
                self.assertNotIn("PRIVATE_BROWSER_VALUE", str(history))
                self.assertEqual(store.count("application_attempts"), 0)
                with patch("services.applications.mock_adapter.sync_playwright",
                           side_effect=AssertionError("Failed replay opened a browser")):
                    replay = apply_mock(store, app_id, fixture, root,
                                        request_id="failed-request")
                self.assertEqual(replay["state"], "REVIEW_REQUIRED")
                retry = apply_mock(store, app_id, fixture, root,
                                   request_id="explicit-new-request")
                self.assertEqual(retry["state"], "REVIEW_REQUIRED")
                later = read_attempt_history(store, "fixture", app_id)["attempts"]
                self.assertEqual(later, [])
                self.assertEqual(store.count("application_attempts"), 0)
                self.assertEqual(httpx.get(fixture + "/_test/request-counts").json(),
                                 {"review": 0, "submit": 0})
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
