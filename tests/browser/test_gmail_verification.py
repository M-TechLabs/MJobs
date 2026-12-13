"""Synthetic Gmail API/browser handoff without contacting a mailbox."""
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.gmail_verification import create_gmail_verification_router
from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from tests.integration import test_gmail_verification_api as mailbox_fixture


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class GmailVerificationBrowserTests(unittest.TestCase):
    def test_user_connects_scans_reviews_copies_and_disconnects_without_continuation(self):
        fixture = mailbox_fixture.GmailVerificationApiTests()
        fixture.setUp()
        server = thread = sock = None
        try:
            before = fixture.store.application(fixture.application_id)
            with patch("apps.api.gmail_verification.create_gmail_verification_router",
                       side_effect=lambda store: create_gmail_verification_router(
                           store, client_factory=fixture._client_factory)):
                app = create_app(fixture.store, "http://127.0.0.1:1", fixture.root,
                                 "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=run_owned_browser_server, args=(server,),
                                      kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("Owned Gmail fixture API did not start")
                time.sleep(0.02)
            external, errors = [], []
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context()

                def local_only(route):
                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()

                context.route("**/*", local_only)
                # Keep the real workstation clipboard untouched while exercising
                # the application's explicit browser clipboard event.
                context.add_init_script("""
                    window.syntheticCopiedValues = [];
                    Object.defineProperty(navigator, 'clipboard', {value: {
                        writeText: async value => { window.syntheticCopiedValues.push(value); }
                    }});
                """)
                page = context.new_page()
                page.set_default_timeout(10000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(origin, wait_until="domcontentloaded")
                page.get_by_label("Active profile", exact=True).select_option("fixture")
                nav = page.get_by_role("navigation", name="Main navigation")
                nav.get_by_role("button").filter(has_text="Applications").click()
                page.get_by_role("region", name="Not tracked", exact=True).get_by_role(
                    "button", name=fixture.store.job(before["job_id"])["title"], exact=False).click()
                panel = page.get_by_role("region", name="Read-only mailbox verification")
                expect(panel).to_be_visible()
                expect(panel).to_contain_text(
                    "When you start a scan, MJobs requests headers from up to 10 recent messages through Google’s Gmail service.")
                expect(panel).to_contain_text(
                    "MJobs may fetch those message bodies to look for a code or link.")
                expect(panel).to_contain_text("Results appear here for your review.")
                expect(panel).to_contain_text("The scan leaves your mailbox messages unchanged.")
                expect(panel.get_by_role("button", name="Scan recent verification messages",
                                         exact=True)).to_be_disabled()
                self.assertEqual(fixture.requests, [])

                invalid_token = "synthetic-private-invalid-" + ("X" * 5000)
                invalid = context.request.put(
                    origin + "/profiles/fixture/gmail-verification",
                    data={"refresh_token": invalid_token})
                self.assertEqual(invalid.status, 422)
                self.assertNotIn("synthetic-private-invalid", invalid.text())
                self.assertFalse(fixture.store.gmail_credential("fixture")["configured"])

                panel.get_by_text("Connect this profile’s Gmail mailbox", exact=True).click()
                token = panel.get_by_label("Read-only Gmail refresh token", exact=True)
                token.fill(mailbox_fixture._TOKEN)
                panel.get_by_label("I authorize read-only access to this mailbox", exact=True).check()
                panel.get_by_role("button", name="Save Gmail connection", exact=True).click()
                expect(token).to_have_value("")
                expect(panel.get_by_text("Connection saved for this profile.", exact=False)).to_be_visible()
                self.assertEqual(fixture.requests, [])
                self.assertFalse(fixture.store.gmail_credential("other")["configured"])
                exported = context.request.get(origin + "/profiles/fixture/exports/backup.json")
                self.assertEqual(exported.status, 200)
                for private_marker in (mailbox_fixture._TOKEN, "encrypted_refresh_token",
                                       "profile_gmail_credentials"):
                    self.assertNotIn(private_marker, exported.text())
                self.assertTrue(fixture.store.gmail_credential("fixture")["configured"])

                panel.get_by_role("button", name="Scan recent verification messages", exact=True).click()
                candidates = panel.get_by_role("list", name="Verification candidates")
                expect(candidates).to_contain_text("738214")
                expect(candidates).to_contain_text("jobs@greenhouse.io")
                expect(candidates.get_by_label("Verification destination 1", exact=True)).to_have_value(
                    mailbox_fixture._LINK)
                expect(candidates.get_by_role("link")).to_have_count(0)
                self.assertEqual(page.evaluate("window.syntheticCopiedValues"), [])
                panel.get_by_role("button", name="Copy code 1", exact=True).click()
                expect(panel.get_by_text("Code copied. Continue verification yourself.", exact=True)).to_be_visible()
                self.assertEqual(page.evaluate("window.syntheticCopiedValues"), ["738214"])
                self.assertEqual(page.url, origin + "/")
                self.assertEqual(fixture.store.application(fixture.application_id)["state"], before["state"])
                panel.get_by_role("button", name="Copy link 1", exact=True).click()
                self.assertEqual(page.evaluate("window.syntheticCopiedValues"), ["738214", mailbox_fixture._LINK])
                self.assertEqual(page.url, origin + "/")
                after = fixture.store.application(fixture.application_id)
                self.assertEqual(after["state"], before["state"])
                self.assertEqual(after["confirmation"], before["confirmation"])
                self.assertTrue(all(request.method == "GET" for request in fixture.requests
                                    if request.url.host == "gmail.googleapis.com"))
                self.assertEqual(len(fixture._scan_audits()), 1)

                panel.get_by_role("button", name="Disconnect Gmail", exact=True).click()
                expect(panel.get_by_text("Gmail connection removed.", exact=True)).to_be_visible()
                expect(panel.get_by_role("list", name="Verification candidates")).to_have_count(0)
                self.assertFalse(fixture.store.gmail_credential("fixture")["configured"])
                self.assertTrue(any(request.url.path == "/revoke" for request in fixture.requests))
                page.get_by_label("Active profile", exact=True).select_option("other")
                expect(page.get_by_role("list", name="Verification candidates")).to_have_count(0)
                self.assertFalse(context.request.get(origin + "/health").json()[
                    "external_submission_enabled"])
                self.assertEqual(external, [])
                self.assertEqual(errors, [])
                context.close()
                browser.close()
        finally:
            if server is not None:
                server.should_exit = True
            if thread is not None:
                thread.join(timeout=10)
            if sock is not None:
                sock.close()
            fixture.tearDown()
            if thread is not None:
                self.assertFalse(thread.is_alive(), "Owned Gmail fixture API must stop")
