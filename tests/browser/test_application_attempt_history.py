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
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    record_mock_slot_reviews,
)
from tests.integration.test_spine import PROFILE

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
            store.migrate(); store.bind_workspace_mode("FIXTURE"); store.save_profile(
                profile_with_exact_country_marked_ordinary(PROFILE))
            discover(store, fixture, "fixture")
            verify_discovered_jobs(store)
            job = store.jobs("fixture")[0]
            app_id = prepare(store, job["id"], "fixture", root)
            record_mock_slot_reviews(store, app_id, fixture)
            dry_request_id = "browser-request-1"
            dry_session = FixtureMockBrowserSession(
                operation_id=dry_request_id, application_id=app_id,
                profile_id="fixture", origin=fixture,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            result = apply_mock(store, app_id, fixture, root, request_id=dry_request_id,
                                fixture_browser_session=dry_session)
            self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
            with patch("services.applications.mock_adapter.sync_playwright", side_effect=AssertionError("Replay opened a browser")):
                self.assertEqual(apply_mock(store, app_id, fixture, root,
                    request_id=dry_request_id,
                    fixture_browser_session=dry_session)["state"], "DRY_RUN_COMPLETE")
            history = read_attempt_history(store, "fixture", app_id)
            self.assertEqual(len(history["attempts"]), 1)
            attempt = history["attempts"][0]
            dry_attempt_id = attempt["attempt_id"]
            self.assertEqual(
                [step.split(":", 1)[0] for step in attempt["steps"]], APPLICATION_STEPS[:8])
            self.assertEqual([step.split(":", 1)[1] for step in attempt["steps"]],
                             ["COMPLETED"] * 8)
            self.assertEqual(attempt["current_step"], "VALIDATE")
            self.assertEqual(attempt["state"], "DRY_RUN_COMPLETE")
            self.assertIsNone(attempt["confirmation"])
            self.assertTrue(attempt["finished_at"])
            self.assertEqual(httpx.get(fixture + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            reopened = Store(url)
            cleanup.callback(reopened.engine.dispose)
            self.assertEqual(read_attempt_history(reopened, "fixture", app_id), history)
            submit_request_id = "browser-synthetic-submit"
            submit_session = FixtureMockBrowserSession(
                operation_id=submit_request_id, application_id=app_id,
                profile_id="fixture", origin=fixture,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=30))
            submitted = apply_mock(reopened, app_id, fixture, root, submit=True,
                                   request_id=submit_request_id,
                                   fixture_browser_session=submit_session)
            self.assertEqual(submitted["state"], "CONFIRMED")
            self.assertEqual(submitted["trace"][-2:], ["SUBMIT", "VERIFY_CONFIRMATION"])
            self.assertIsNotNone(submitted["confirmation"])
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("Replay opened a browser")):
                replay = apply_mock(reopened, app_id, fixture, root, submit=True,
                                    request_id=submit_request_id,
                                    fixture_browser_session=submit_session)
            self.assertEqual(replay, submitted)
            self.assertEqual(httpx.get(fixture + "/ats/receipts/" + app_id).json()["submission_count"], 1)
            submit_attempt_id = attempt_id_for_request(app_id, submit_request_id)
            history = read_attempt_history(reopened, "fixture", app_id)
            self.assertEqual(len(history["attempts"]), 2)
            attempts_by_id = {row["attempt_id"]: row for row in history["attempts"]}
            self.assertEqual(set(attempts_by_id), {dry_attempt_id, submit_attempt_id})
            dry_attempt = attempts_by_id[dry_attempt_id]
            submit_attempt = attempts_by_id[submit_attempt_id]
            self.assertEqual(dry_attempt["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(dry_attempt["steps"][-1], "VALIDATE:COMPLETED")
            self.assertEqual(submit_attempt["state"], "CONFIRMED")
            self.assertEqual([step.split(":", 1)[0] for step in submit_attempt["steps"]],
                             APPLICATION_STEPS)
            self.assertEqual([step.split(":", 1)[1] for step in submit_attempt["steps"]],
                             ["COMPLETED"] * len(APPLICATION_STEPS))
            expected_scoped_receipt = {
                "reference_number": submitted["confirmation"]["reference_number"],
                "timestamp": submitted["confirmation"]["timestamp"],
            }
            self.assertEqual(submit_attempt["confirmation"], expected_scoped_receipt)
            self.assertNotIn(submitted["confirmation"]["confirmation_url"],
                             repr(submit_attempt["confirmation"]))
            self.assertNotIn(submitted["confirmation"]["confirmation_text"],
                             repr(submit_attempt["confirmation"]))
            reopened_after_submit = Store(url)
            cleanup.callback(reopened_after_submit.engine.dispose)
            persisted_history = read_attempt_history(reopened_after_submit, "fixture", app_id)
            self.assertEqual(persisted_history, history)
            self.assertEqual(len(persisted_history["attempts"]), 2)
            persisted_by_id = {row["attempt_id"]: row for row in persisted_history["attempts"]}
            self.assertEqual(set(persisted_by_id), {dry_attempt_id, submit_attempt_id})
            persisted_dry = persisted_by_id[dry_attempt_id]
            persisted_submit = persisted_by_id[submit_attempt_id]
            self.assertEqual(persisted_dry["state"], "DRY_RUN_COMPLETE")
            self.assertEqual(persisted_dry["steps"][-1], "VALIDATE:COMPLETED")
            self.assertEqual([step.split(":", 1)[0] for step in persisted_submit["steps"]],
                             APPLICATION_STEPS)
            self.assertEqual(persisted_submit["steps"], [f"{step}:COMPLETED" for step in APPLICATION_STEPS])
            self.assertEqual(persisted_submit["state"], "CONFIRMED")
            self.assertEqual(persisted_submit["confirmation"], expected_scoped_receipt)
            self.assertNotIn(submitted["confirmation"]["confirmation_url"],
                             repr(persisted_submit["confirmation"]))
            self.assertNotIn(submitted["confirmation"]["confirmation_text"],
                             repr(persisted_submit["confirmation"]))
            self.assertEqual(httpx.get(fixture + "/ats/receipts/" + app_id).json()["submission_count"], 1)
            app = create_app(reopened_after_submit, fixture, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated history API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    external = []
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url); route.abort()
                        else:
                            route.continue_()
                    context.route("**/*", local_only)
                    page = context.new_page(); page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                    for _ in range(2):
                        page.reload(wait_until="domcontentloaded")
                        page.get_by_role("navigation", name="Main navigation").get_by_role("button", name="Applications", exact=False).click()
                        page.get_by_role("region", name="Application pipeline").get_by_role(
                            "button", name=job["title"], exact=False).click()
                        panel = page.get_by_role("region", name="Durable attempt history", exact=True)
                        expect(panel).to_contain_text(attempt["attempt_id"])
                        expect(panel).to_contain_text("DRY_RUN_COMPLETE")
                        expect(panel).to_contain_text("VALIDATE:COMPLETED")
                        expect(panel).to_contain_text(attempt["finished_at"])
                        expect(panel).to_contain_text("Frozen inputs: profile version")
                        expect(panel).to_contain_text("Browser file selection verified")
                        expect(panel).to_contain_text("not proof of provider acceptance")
                        self.assertEqual(len(attempt["verified_uploads"]), 2)
                        panel.get_by_role("button", name="Refresh attempt history").click()
                        expect(panel).to_contain_text(attempt["attempt_id"])
                    response = context.request.get(f"{origin}/profiles/other/applications/{app_id}/attempt-history")
                    self.assertEqual(response.status, 404)
                    self.assertFalse(external)
                    context.close(); browser.close()
            finally:
                server.should_exit = True; thread.join(timeout=10); sock.close()
                self.assertFalse(thread.is_alive())

    def test_failed_browser_phase_is_immutable_when_user_starts_a_new_run(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-attempt-failure-") as directory, fixture_server() as fixture:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'test.db').as_posix()}")
            try:
                store.migrate(); store.bind_workspace_mode("FIXTURE"); store.save_profile(
                    profile_with_exact_country_marked_ordinary(PROFILE))
                discover(store, fixture, "fixture")
                verify_discovered_jobs(store)
                app_id = prepare(store, store.jobs("fixture")[0]["id"], "fixture", root)
                record_mock_slot_reviews(store, app_id, fixture)
                def fail_after_navigation():
                    if store.application(app_id)["state"] == "FILLING":
                        raise RuntimeError("PRIVATE_BROWSER_VALUE must not enter history")
                with self.assertRaisesRegex(RuntimeError, "PRIVATE_BROWSER_VALUE"):
                    apply_mock(store, app_id, fixture, root, request_id="failed-request", check=fail_after_navigation)
                first = read_attempt_history(store, "fixture", app_id)["attempts"][0]
                self.assertEqual(first["state"], "REVIEW_REQUIRED")
                self.assertEqual(first["steps"], ["NAVIGATE:FAILED"])
                self.assertTrue(first["finished_at"])
                self.assertEqual(first["error_code"], "APPLICATION_EXECUTION_FAILED")
                self.assertNotIn("PRIVATE_BROWSER_VALUE", str(first))
                with patch("services.applications.mock_adapter.sync_playwright", side_effect=AssertionError("Failed replay opened a browser")):
                    with self.assertRaisesRegex(AttemptConflict, "REVIEW_REQUIRED"):
                        apply_mock(store, app_id, fixture, root, request_id="failed-request")
                retry = apply_mock(store, app_id, fixture, root, request_id="explicit-new-request")
                self.assertEqual(retry["state"], "DRY_RUN_COMPLETE")
                later = read_attempt_history(store, "fixture", app_id)["attempts"]
                self.assertEqual(len(later), 2)
                self.assertEqual(next(row for row in later if row["attempt_id"] == first["attempt_id"]), first)
            finally:
                store.engine.dispose()
