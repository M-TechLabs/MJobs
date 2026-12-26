"""Applications progressive-disclosure browser coverage (item 67).

Isolated loopback FastAPI app, disposable sanitized SQLite fixture, headless
Chromium and local-only request routing. Covers accessible trigger names,
on-demand external form focus, keyboard activation, reduced motion, state
preservation across collapse, and no horizontal overflow at 390px.
"""
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class ApplicationsProgressiveDisclosureBrowserTests(unittest.TestCase):
    def test_focus_keyboard_reduced_motion_state_and_390px_width(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-item67-disclosure-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
            job = store.jobs("fixture")[0]
            prepare(store, job["id"], "fixture", root)
            app = create_app(
                store,
                "http://127.0.0.1:1",
                root,
                "redis://127.0.0.1:1/0",
                operation_mode="FIXTURE",
            )
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(
                uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=3)
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            external: list[str] = []
            page_errors: list[str] = []
            writes: list[tuple[str, str]] = []
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Applications disclosure API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        # Desktop: focus, keyboard, reduced motion and state preservation.
                        context = browser.new_context(
                            viewport={"width": 1440, "height": 900}, service_workers="block"
                        )
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture');"
                            "localStorage.setItem('mjobs-theme', 'light');"
                        )

                        def local_only(route):
                            request = route.request
                            parsed = urlsplit(request.url)
                            if parsed.netloc != urlsplit(origin).netloc:
                                external.append(request.url)
                                route.abort()
                                return
                            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                                writes.append((request.method, parsed.path))
                            route.continue_()

                        context.route("**/*", local_only)
                        page = context.new_page()
                        page.set_default_timeout(10000)
                        page.on("pageerror", lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until="domcontentloaded")
                        page.get_by_role("navigation", name="Main navigation").get_by_role(
                            "button", name=re.compile(r"^Applications")
                        ).click()
                        pipeline = page.get_by_role(
                            "region", name="Application pipeline", exact=True
                        )
                        card = pipeline.get_by_role(
                            "button", name=job["title"], exact=False
                        )
                        expect(card).to_be_visible()
                        card.click()
                        expect(
                            page.get_by_role("heading", name="Application details", exact=True)
                        ).to_be_visible()
                        expect(
                            page.get_by_role("region", name="Application tracking")
                        ).to_be_visible()

                        # External form is collapsed until its accessible trigger opens it.
                        company = page.get_by_label(
                            "External application company", exact=True
                        )
                        external_trigger = page.get_by_role(
                            "button",
                            name="Log an application completed outside MJobs",
                            exact=True,
                        )
                        expect(external_trigger).to_have_attribute("aria-expanded", "false")
                        expect(company).not_to_be_visible()
                        page.locator(".applications-screen .page-header").get_by_role(
                            "button", name="Log external application", exact=True
                        ).click()
                        expect(external_trigger).to_have_attribute("aria-expanded", "true")
                        expect(company).to_be_visible()
                        expect(company).to_be_focused()
                        expect(
                            page.locator("#application-external-form-panel")
                        ).to_be_visible()

                        # Reduced motion removes the disclosure chevron transition.
                        page.emulate_media(reduced_motion="reduce")
                        chevron = page.locator(
                            '.app-external-section .app-disclosure-chevron'
                        )
                        transition = chevron.evaluate(
                            "el => { const s = getComputedStyle(el);"
                            " return {property: s.transitionProperty, duration: s.transitionDuration}; }"
                        )
                        self.assertTrue(
                            transition["property"] == "none"
                            or transition["duration"] in {"0s", "0.0s"},
                            transition,
                        )
                        expect(company).to_be_focused()

                        # Keyboard closes and reopens the external disclosure, focusing the form on demand.
                        external_trigger.focus()
                        page.keyboard.press("Enter")
                        expect(external_trigger).to_have_attribute("aria-expanded", "false")
                        expect(company).not_to_be_visible()
                        page.keyboard.press("Space")
                        expect(external_trigger).to_have_attribute("aria-expanded", "true")
                        expect(company).to_be_visible()
                        expect(company).to_be_focused()

                        # Advanced preparation controls are collapsed and keyboard operable.
                        advanced_trigger = page.get_by_role(
                            "button", name="Advanced preparation", exact=True
                        )
                        expect(advanced_trigger).to_have_attribute("aria-expanded", "false")
                        preference = page.get_by_role(
                            "region", name="Application automation preference", exact=True
                        )
                        email_review = page.get_by_role(
                            "region", name="Review email status", exact=True
                        )
                        tasks = page.get_by_role("region", name="Application tasks")
                        rehearsal = page.get_by_role(
                            "region", name="Local application rehearsal", exact=True
                        )
                        expect(preference).not_to_be_visible()
                        expect(email_review).not_to_be_visible()
                        expect(tasks).not_to_be_visible()
                        # Rehearsal remains a visible safety review surface outside the fold.
                        expect(rehearsal).to_be_visible()
                        advanced_trigger.focus()
                        page.keyboard.press("Enter")
                        expect(advanced_trigger).to_have_attribute("aria-expanded", "true")
                        expect(advanced_trigger).to_be_focused()
                        expect(preference).to_be_visible()
                        expect(email_review).to_be_visible()
                        expect(tasks).to_be_visible()

                        # Keyboard focus ring is visible on the disclosure trigger.
                        advanced_trigger.focus()
                        page.keyboard.press("Tab")
                        page.keyboard.press("Shift+Tab")
                        outline = advanced_trigger.evaluate(
                            "el => { const s = getComputedStyle(el);"
                            " return {style: s.outlineStyle, width: s.outlineWidth}; }"
                        )
                        self.assertEqual(outline["style"], "solid", outline)
                        self.assertEqual(outline["width"], "3px", outline)

                        # Draft policy and email text survive collapsing/reopening (children stay mounted).
                        mode = preference.get_by_label(
                            "Preferred application mode", exact=True
                        )
                        mode.select_option("ASSISTED")
                        draft = email_review.get_by_label(
                            "Paste email text", exact=True
                        )
                        draft.fill("Synthetic email status draft for disclosure state")
                        advanced_trigger.focus()
                        page.keyboard.press("Space")
                        expect(advanced_trigger).to_have_attribute("aria-expanded", "false")
                        expect(preference).not_to_be_visible()
                        page.keyboard.press("Enter")
                        expect(advanced_trigger).to_have_attribute("aria-expanded", "true")
                        expect(mode).to_have_value("ASSISTED")
                        expect(draft).to_have_value(
                            "Synthetic email status draft for disclosure state"
                        )
                        self.assertEqual(writes, [], "Disclosure interactions must not write")
                        context.close()

                        # Mobile 390px: no horizontal overflow in collapsed or expanded states.
                        mobile = browser.new_context(
                            viewport={"width": 390, "height": 844},
                            color_scheme="dark",
                            service_workers="block",
                        )
                        mobile.add_init_script(
                            "localStorage.setItem('mjobs-profile', 'fixture');"
                            "localStorage.setItem('mjobs-theme', 'dark');"
                        )
                        mobile.route("**/*", local_only)
                        phone = mobile.new_page()
                        phone.set_default_timeout(10000)
                        phone.on("pageerror", lambda error: page_errors.append(str(error)))
                        phone.goto(origin, wait_until="domcontentloaded")
                        phone.locator(".mobile-bottom-nav").get_by_role(
                            "button", name=re.compile(r"^Applications")
                        ).click()
                        mobile_card = phone.get_by_role(
                            "region", name="Application pipeline", exact=True
                        ).get_by_role("button", name=job["title"], exact=False)
                        expect(mobile_card).to_be_visible()
                        mobile_card.click()
                        expect(
                            phone.get_by_role("heading", name="Application details", exact=True)
                        ).to_be_visible()
                        expect(
                            phone.get_by_role("region", name="Application tracking")
                        ).to_be_visible()

                        def widths():
                            return phone.evaluate(
                                "() => ({inner: window.innerWidth,"
                                " document: document.documentElement.scrollWidth,"
                                " body: document.body.scrollWidth})"
                            )

                        initial = widths()
                        self.assertLessEqual(initial["document"], initial["inner"], initial)
                        self.assertLessEqual(initial["body"], initial["inner"], initial)
                        phone.get_by_role(
                            "button", name="Advanced preparation", exact=True
                        ).click()
                        expect(
                            phone.get_by_role(
                                "region", name="Application automation preference", exact=True
                            )
                        ).to_be_visible()
                        expanded_prep = widths()
                        self.assertLessEqual(
                            expanded_prep["document"], expanded_prep["inner"], expanded_prep
                        )
                        self.assertLessEqual(
                            expanded_prep["body"], expanded_prep["inner"], expanded_prep
                        )
                        phone.get_by_role(
                            "button",
                            name="Log an application completed outside MJobs",
                            exact=True,
                        ).click()
                        phone_company = phone.get_by_label(
                            "External application company", exact=True
                        )
                        expect(phone_company).to_be_visible()
                        expect(phone_company).to_be_focused()
                        expanded_form = widths()
                        self.assertLessEqual(
                            expanded_form["document"], expanded_form["inner"], expanded_form
                        )
                        self.assertLessEqual(
                            expanded_form["body"], expanded_form["inner"], expanded_form
                        )
                        mobile.close()
                    finally:
                        browser.close()
                self.assertEqual(external, [], external)
                self.assertEqual(page_errors, [], page_errors)
                self.assertEqual(writes, [], writes)
            finally:
                server.should_exit = True
                try:
                    thread.join(timeout=10)
                finally:
                    sock.close()
                    store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
