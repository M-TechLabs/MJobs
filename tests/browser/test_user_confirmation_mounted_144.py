"""Mounted user-reported confirmation survives API/store restart and a fresh session (#144)."""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.confirmation_recovery import ACTION as CONFIRMATION_CHECK_ACTION
from services.applications.user_confirmation import ACTION as USER_CONFIRMATION_ACTION
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]

EXTERNAL_COMPANY = "Synthetic Mounted Confirmation Employer"
EXTERNAL_TITLE = "Mounted Confirmation Specialist"
EXTERNAL_URL = "https://apply.example.invalid/mounted-confirmation-role"
CONFIRMED_AT = "2026-12-25T12:30:00Z"
CONFIRMATION_URL = "https://careers.example.invalid/applications/receipt/144"
CONFIRMATION_TEXT = "Synthetic confirmation text for the mounted readback fixture."
REFERENCE_NUMBER = "SYNTH-MOUNTED-144"


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class UserConfirmationMountedBrowserTests(unittest.TestCase):
    def _serve(self, store, root, mock_origin):
        app = create_app(store, mock_origin, root,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        try:
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Isolated mounted user-confirmation API did not start")
                time.sleep(0.02)
        except BaseException:
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()
            raise
        return server, thread, sock, origin

    def _stop(self, server, thread, sock):
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        self.assertFalse(thread.is_alive())

    def _local_context(self, browser, origin):
        context = browser.new_context()
        requests = []
        external = []
        origin_netloc = urlsplit(origin).netloc

        def local_only(route):
            request = route.request
            parsed = urlsplit(request.url)
            if parsed.scheme in {"http", "https"}:
                requests.append((request.method, parsed.path))
                if parsed.netloc != origin_netloc:
                    external.append(request.url)
                    route.abort()
                    return
            route.continue_()

        context.route("**/*", local_only)
        return context, requests, external

    def _user_confirmations(self, store, application_id):
        with store.engine.connect() as connection:
            return [dict(row) for row in connection.execute(
                select(m.audit.c.action, m.audit.c.payload).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == USER_CONFIRMATION_ACTION,
                ).order_by(m.audit.c.timestamp, m.audit.c.id)
            ).mappings()]

    def _confirmation_checks(self, store, application_id):
        with store.engine.connect() as connection:
            return [row for row in connection.execute(
                select(m.audit.c.id).where(
                    m.audit.c.entity_id == application_id,
                    m.audit.c.action == CONFIRMATION_CHECK_ACTION,
                )
            ).scalars()]

    def _assert_application_state(self, page, state, label):
        status = page.get_by_role("status", name="Application state", exact=True)
        expect(status).to_be_visible()
        if status.get_attribute("data-application-state") is None:
            # Protected main exposes the raw state code on this status element.
            expect(status).to_have_text(state)
        else:
            # The redesigned route exposes both the machine state and its label.
            expect(status).to_have_attribute("data-application-state", state)
            expect(status).to_have_text(label)

    def test_user_reported_confirmation_reads_back_after_restart_and_fresh_session(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-mounted-user-confirmation-") as directory:
            root = Path(directory)
            database = root / "mounted-confirmation.db"
            db_url = f"sqlite:///{database.as_posix()}"
            store = Store(db_url)
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                store.save_profile(dict(PROFILE))

                # One fictional uncertain mock application proves existing
                # read-only recovery semantics remain present beside the report.
                with fixture_server() as mock_origin:
                    discover(store, mock_origin, "fixture")
                    mock_job = store.jobs("fixture")[0]
                    mock_app_id = prepare(store, mock_job["id"], "fixture", root)
                    store.transition(mock_app_id, ["PREPARED"], "FILLING", "NAVIGATE")
                    store.transition(mock_app_id, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
                    store.transition(mock_app_id, ["READY_TO_SUBMIT"], "SUBMITTING")
                    store.transition(mock_app_id, ["SUBMITTING"], "SUBMISSION_UNCONFIRMED")

                baseline_operations = store.count("worker_operations")
                baseline_attempts = store.count(m.attempts.name)

                with patch("services.applications.confirmation_recovery.MockClient",
                           side_effect=AssertionError("No provider access is allowed")), \
                        patch("services.applications.mock_adapter._receipt",
                              side_effect=AssertionError("No provider receipt is allowed")), \
                        patch("services.applications.mock_adapter.sync_playwright",
                              side_effect=AssertionError("No browser launch is allowed")):
                    server, thread, sock, origin = self._serve(store, root, mock_origin)
                    try:
                        with sync_playwright() as playwright:
                            browser = playwright.chromium.launch(headless=True)
                            try:
                                context, requests, external = self._local_context(browser, origin)
                                page = context.new_page()
                                page.set_default_timeout(8000)
                                page.goto(origin, wait_until="domcontentloaded")
                                page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
                                page.reload(wait_until="domcontentloaded")
                                page.get_by_role("navigation", name="Main navigation").get_by_role(
                                    "button", name="Applications", exact=False).click()

                                # The Applications header action opens the
                                # accessible external-application disclosure on
                                # the redesigned route and focuses its first
                                # field; protected main keeps the form expanded
                                # and focuses that same field.
                                page.locator(".applications-screen .page-header").get_by_role(
                                    "button", name="Log external application", exact=True).click()
                                company = page.get_by_label(
                                    "External application company", exact=True)
                                expect(company).to_be_visible()
                                expect(company).to_be_focused()
                                company.fill(EXTERNAL_COMPANY)
                                page.get_by_label("External application title", exact=True).fill(
                                    EXTERNAL_TITLE)
                                page.get_by_label("External application URL", exact=True).fill(
                                    EXTERNAL_URL)
                                page.get_by_label("External application source", exact=True).select_option(
                                    "REFERRAL")
                                page.get_by_label("External application date and time", exact=True).fill(
                                    "2026-10-03T09:30")
                                with page.expect_response(
                                    lambda response: response.url.endswith("/user-confirmation/latest")
                                    and response.request.method == "GET"
                                ) as initial_read:
                                    page.get_by_role(
                                        "button", name="Record external application", exact=True).click()
                                self.assertEqual(initial_read.value.status, 200)
                                self.assertEqual(initial_read.value.json(), {"result": None})

                                applications = store.applications("fixture")
                                external_rows = [row for row in applications
                                                 if row["title"] == EXTERNAL_TITLE]
                                self.assertEqual(len(external_rows), 1)
                                application_id = external_rows[0]["id"]
                                self.assertEqual(external_rows[0]["company"], EXTERNAL_COMPANY)
                                self.assertEqual(external_rows[0]["state"], "EXTERNALLY_APPLIED")
                                self.assertEqual(external_rows[0]["target"], "EXTERNAL_REPORTED")
                                self.assertIsNone(external_rows[0]["confirmation"])

                                confirm_region = page.get_by_role(
                                    "region", name="Record user-reported confirmation", exact=True)
                                expect(confirm_region).to_be_visible()
                                expect(confirm_region).to_contain_text(
                                    "Entries are marked as reported by you.")
                                confirm_region.get_by_label(
                                    "Confirmation time (ISO-8601 with timezone)", exact=True).fill(
                                        CONFIRMED_AT)
                                confirm_region.get_by_label(
                                    "Confirmation web address", exact=True).fill(CONFIRMATION_URL)
                                confirm_region.get_by_label(
                                    "Confirmation message", exact=True).fill(CONFIRMATION_TEXT)
                                confirm_region.get_by_label(
                                    "Reference number", exact=True).fill(REFERENCE_NUMBER)
                                with page.expect_response(
                                    lambda response: response.url.endswith(
                                        f"/profiles/fixture/applications/{application_id}/user-confirmation")
                                    and response.request.method == "POST"
                                ) as saved_response:
                                    confirm_region.get_by_role(
                                        "button", name="Record user-reported confirmation",
                                        exact=True).click()
                                self.assertEqual(saved_response.value.status, 200)
                                saved_body = saved_response.value.json()
                                self.assertEqual(saved_body["attribution"], "USER_REPORTED")
                                self.assertEqual(saved_body["source"], "USER_REPORTED")
                                self.assertFalse(saved_body["detected"])
                                self.assertFalse(saved_body["provider_receipt_verified"])
                                self.assertFalse(saved_body["replayed"])
                                self.assertEqual(saved_body["confirmed_at"], CONFIRMED_AT)
                                self.assertEqual(saved_body["confirmation_url"], CONFIRMATION_URL)
                                self.assertEqual(saved_body["confirmation_text"], CONFIRMATION_TEXT)
                                self.assertEqual(saved_body["reference_number"], REFERENCE_NUMBER)

                                summary = confirm_region.get_by_role(
                                    "status", name="User-reported confirmation", exact=True)
                                expect(summary).to_contain_text("Confirmation reported by you")
                                expect(summary).to_contain_text(
                                    "(not automatically detected and not provider-verified)")
                                expect(summary).to_contain_text(CONFIRMED_AT)
                                expect(summary).to_contain_text(CONFIRMATION_URL)
                                expect(summary).to_contain_text(CONFIRMATION_TEXT)
                                expect(summary).to_contain_text(REFERENCE_NUMBER)
                                expect(confirm_region.get_by_role(
                                    "button", name="Correct report", exact=True)).to_be_enabled()
                                expect(confirm_region.get_by_role(
                                    "button", name="Undo report", exact=True)).to_be_enabled()
                                self._assert_application_state(
                                    page, "EXTERNALLY_APPLIED", "Externally applied")
                                expect(page.locator(".app-confirmation-pre")).to_have_count(0)

                                posts = sorted(request for request in requests if request[0] != "GET")
                                self.assertEqual(posts, sorted([
                                    ("POST", "/applications/external"),
                                    ("POST", f"/profiles/fixture/applications/{application_id}/user-confirmation"),
                                ]))
                                for method, path in requests:
                                    if method == "POST":
                                        self.assertNotIn("confirmation-check", path)
                                        self.assertNotIn("mock-run", path)
                                        self.assertNotIn("submit", path)
                                self.assertEqual(external, [])

                                stored = self._user_confirmations(store, application_id)
                                self.assertEqual(len(stored), 1)
                                payload = stored[0]["payload"]
                                self.assertEqual(payload["attribution"], "USER_REPORTED")
                                self.assertEqual(payload["source"], "USER_REPORTED")
                                self.assertFalse(payload["detected"])
                                self.assertFalse(payload["provider_receipt_verified"])
                                self.assertEqual(payload["confirmed_at"], CONFIRMED_AT)
                                self.assertEqual(payload["confirmation_url"], CONFIRMATION_URL)
                                self.assertEqual(payload["confirmation_text"], CONFIRMATION_TEXT)
                                self.assertEqual(payload["reference_number"], REFERENCE_NUMBER)
                                self.assertEqual(store.application(application_id)["state"],
                                                 "EXTERNALLY_APPLIED")
                                self.assertIsNone(store.application(application_id)["confirmation"])
                                self.assertEqual(self._confirmation_checks(store, application_id), [])
                                self.assertEqual(store.count("worker_operations"), baseline_operations)
                                self.assertEqual(store.count(m.attempts.name), baseline_attempts)
                                saved_audit_count = store.count("audit_events")
                                context.close()
                            finally:
                                browser.close()
                    finally:
                        self._stop(server, thread, sock)

                    store.engine.dispose()
                    reopened = Store(db_url)
                    try:
                        reopened.migrate()
                        reopened.bind_workspace_mode("FIXTURE")
                        server2, thread2, sock2, origin2 = self._serve(
                            reopened, root, mock_origin)
                        try:
                            with sync_playwright() as playwright:
                                browser = playwright.chromium.launch(headless=True)
                                try:
                                    context, requests2, external2 = self._local_context(
                                        browser, origin2)
                                    page = context.new_page()
                                    page.set_default_timeout(8000)
                                    page.goto(origin2, wait_until="domcontentloaded")
                                    page.evaluate(
                                        "localStorage.setItem('mjobs-profile', 'fixture')")
                                    page.reload(wait_until="domcontentloaded")
                                    page.get_by_role("navigation", name="Main navigation").get_by_role(
                                        "button", name="Applications", exact=False).click()

                                    card = page.locator(".job-card").filter(has_text=EXTERNAL_TITLE)
                                    expect(card).to_be_visible()
                                    with page.expect_response(
                                        lambda response: response.url.endswith(
                                            f"/profiles/fixture/applications/{application_id}/user-confirmation/latest")
                                        and response.request.method == "GET"
                                    ) as readback_response:
                                        card.click()
                                    self.assertEqual(readback_response.value.status, 200)
                                    readback = readback_response.value.json()["result"]
                                    self.assertEqual(readback["confirmation_id"],
                                                     saved_body["confirmation_id"])
                                    self.assertEqual(readback["attribution"], "USER_REPORTED")
                                    self.assertEqual(readback["source"], "USER_REPORTED")
                                    self.assertFalse(readback["detected"])
                                    self.assertFalse(readback["provider_receipt_verified"])
                                    self.assertFalse(readback["replayed"])
                                    self.assertEqual(readback["confirmed_at"], CONFIRMED_AT)
                                    self.assertEqual(readback["confirmation_url"], CONFIRMATION_URL)
                                    self.assertEqual(readback["confirmation_text"], CONFIRMATION_TEXT)
                                    self.assertEqual(readback["reference_number"], REFERENCE_NUMBER)

                                    confirm_region = page.get_by_role(
                                        "region", name="Record user-reported confirmation", exact=True)
                                    expect(confirm_region).to_be_visible()
                                    summary = confirm_region.get_by_role(
                                        "status", name="User-reported confirmation", exact=True)
                                    expect(summary).to_contain_text("Confirmation reported by you")
                                    expect(summary).to_contain_text(
                                        "(not automatically detected and not provider-verified)")
                                    expect(summary).to_contain_text(CONFIRMED_AT)
                                    expect(summary).to_contain_text(CONFIRMATION_URL)
                                    expect(summary).to_contain_text(CONFIRMATION_TEXT)
                                    expect(summary).to_contain_text(REFERENCE_NUMBER)
                                    expect(confirm_region.get_by_role(
                                        "button", name="Correct report", exact=True)).to_be_enabled()
                                    expect(confirm_region.get_by_role(
                                        "button", name="Undo report", exact=True)).to_be_enabled()
                                    self._assert_application_state(
                                        page, "EXTERNALLY_APPLIED", "Externally applied")
                                    expect(page.locator(".app-confirmation-pre")).to_have_count(0)
                                    expect(page.get_by_role(
                                        "region", name="Verify uncertain mock submission",
                                        exact=True)).to_have_count(0)

                                    # The existing uncertain mock recovery panel remains
                                    # read-only and does not auto-check or submit.
                                    mock_card = page.locator(".job-card").filter(
                                        has_text=mock_job["title"])
                                    expect(mock_card).to_be_visible()
                                    with page.expect_response(
                                        lambda response: response.url.endswith(
                                            f"/profiles/fixture/applications/{mock_app_id}/confirmation-check/latest")
                                        and response.request.method == "GET"
                                    ) as check_read:
                                        mock_card.click()
                                    self.assertEqual(check_read.value.status, 200)
                                    self.assertEqual(check_read.value.json(), {"result": None})
                                    recovery = page.get_by_role(
                                        "region", name="Verify uncertain mock submission", exact=True)
                                    expect(recovery).to_be_visible()
                                    check_button = recovery.get_by_role(
                                        "button", name="Check receipt only", exact=True)
                                    expect(check_button).to_be_enabled()
                                    expect(recovery).not_to_contain_text("Fixture receipt verified")
                                    expect(recovery).not_to_contain_text("No verified receipt")
                                    mock_confirmation = page.get_by_role(
                                        "region", name="Record user-reported confirmation", exact=True)
                                    expect(mock_confirmation).to_be_visible()
                                    expect(mock_confirmation.get_by_role(
                                        "status", name="User-reported confirmation",
                                        exact=True)).to_have_count(0)

                                    self.assertEqual(
                                        [request for request in requests2 if request[0] != "GET"], [])
                                    for method, path in requests2:
                                        self.assertNotIn("mock-run", path)
                                        self.assertNotIn("submit", path)
                                        if method == "POST":
                                            self.assertNotIn("confirmation-check", path)
                                    self.assertEqual(external2, [])
                                    context.close()
                                finally:
                                    browser.close()
                        finally:
                            self._stop(server2, thread2, sock2)

                        self.assertEqual(self._user_confirmations(reopened, application_id),
                                         stored)
                        self.assertEqual(reopened.application(application_id)["state"],
                                         "EXTERNALLY_APPLIED")
                        self.assertIsNone(reopened.application(application_id)["confirmation"])
                        self.assertEqual(self._confirmation_checks(reopened, application_id), [])
                        self.assertEqual(self._confirmation_checks(reopened, mock_app_id), [])
                        self.assertEqual(reopened.application(mock_app_id)["state"],
                                         "SUBMISSION_UNCONFIRMED")
                        self.assertIsNone(reopened.application(mock_app_id)["confirmation"])
                        self.assertEqual(reopened.count("worker_operations"), baseline_operations)
                        self.assertEqual(reopened.count(m.attempts.name), baseline_attempts)
                        self.assertEqual(reopened.count("audit_events"), saved_audit_count)
                    finally:
                        reopened.engine.dispose()
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
