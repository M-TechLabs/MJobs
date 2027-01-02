"""Settings navigation dedupe, focus transfer and reduced-motion coverage (item 67).

Isolated loopback FastAPI app, disposable sanitized SQLite fixture, headless
Chromium and local-only request routing. Verifies one visible Settings
destination with preserved aliases/bookmarks, reduced-motion-aware main focus
transfer on desktop and mobile, keyboard activation, safety/status indicators,
and 390/1440 no-overflow behavior without API writes or external requests.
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
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class SettingsNavigationBrowserTests(unittest.TestCase):
    def test_single_settings_destination_focus_keyboard_reduced_motion_and_widths(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-item67-settings-nav-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'fixture.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            with fixture_server() as source_origin:
                discover(store, source_origin, "fixture")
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
                        self.fail("Isolated Settings navigation API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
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

                        def context_for(theme, viewport, reduced_motion):
                            context = browser.new_context(
                                viewport=viewport,
                                color_scheme=theme,
                                reduced_motion=reduced_motion,
                                service_workers="block",
                            )
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile', 'fixture');"
                                f"localStorage.setItem('mjobs-theme', '{theme}');"
                                "window.__scrollCalls = [];"
                                "(function(){const original=Element.prototype.scrollIntoView;"
                                "Element.prototype.scrollIntoView=function(options){"
                                "window.__scrollCalls.push({target:(this.id||this.tagName),"
                                "options: options===undefined?null:JSON.parse(JSON.stringify(options))});"
                                "return original?original.apply(this,arguments):undefined;};})();"
                            )
                            context.route("**/*", local_only)
                            return context

                        def open_page(context):
                            page = context.new_page()
                            page.set_default_timeout(10000)
                            page.on("pageerror", lambda error: page_errors.append(str(error)))
                            page.goto(origin, wait_until="domcontentloaded")
                            page.wait_for_selector(".sidebar, .mobile-bottom-nav")
                            page.wait_for_function(
                                "() => document.querySelector('#active-profile')?.value === 'fixture'"
                            )
                            return page

                        active = "() => ({tag: document.activeElement?.tagName?.toLowerCase() || null,"
                        active += " id: document.activeElement?.id || null,"
                        active += " insideMain: !!document.activeElement?.closest?.('main#main-content')})"

                        # Desktop 1440x900: one Settings destination, indicators, keyboard and focus.
                        desktop = context_for("light", {"width": 1440, "height": 900}, "no-preference")
                        page = open_page(desktop)
                        main_nav = page.get_by_role("navigation", name="Main navigation")
                        settings_button = main_nav.get_by_role("button", name="Settings", exact=True)
                        expect(settings_button).to_have_count(1)
                        expect(main_nav.get_by_role("button", name="AI Settings", exact=True)).to_have_count(0)
                        expect(settings_button).to_have_attribute("data-navigation-destination", "AI Settings")
                        expect(settings_button).not_to_have_attribute("data-navigation-anchor", re.compile(r".+"))
                        page.locator(".workspace-tools summary").click()
                        workspace_nav = page.get_by_role("navigation", name="Workspace tools")
                        expect(workspace_nav.get_by_role("button", name="AI Settings", exact=True)).to_have_count(0)
                        expect(workspace_nav.get_by_role("button", name="Settings", exact=True)).to_have_count(0)
                        expect(workspace_nav.get_by_role("button")).to_have_count(6)
                        sidebar_destinations = page.locator(
                            ".sidebar [data-navigation-destination]"
                        )
                        expect(sidebar_destinations).to_have_count(18)
                        settings_destinations = sidebar_destinations.filter(
                            has=page.locator(".nav-label", has_text=re.compile(r"^Settings$"))
                        )
                        expect(settings_destinations).to_have_count(1)

                        settings_button.click()
                        screen = page.locator(".ai-settings-screen")
                        expect(screen).to_be_visible()
                        expect(page.locator(".app-topbar h1")).to_have_text("Configure workspace settings.")
                        expect(screen.get_by_role("heading", name="Workspace & AI settings", exact=True)).to_be_visible()
                        expect(screen.get_by_role("region", name="AI task settings")).to_be_visible()
                        expect(screen.get_by_role("region", name="Provider credentials")).to_be_visible()
                        expect(screen.get_by_role("region", name="AI cost controls")).to_be_visible()
                        expect(screen.get_by_role("region", name="AI evaluation history")).to_be_visible()
                        expect(page.locator(".persistent-safety")).to_contain_text("Manual review only")
                        expect(page.locator(".persistent-safety")).to_contain_text("External submission OFF")
                        scope = page.locator(".ai-settings-scope-strip")
                        expect(scope).to_contain_text("External apply")
                        expect(scope).to_contain_text("OFF · Review only")
                        expect(page.locator("main > .safety")).to_have_count(0)
                        self.assertEqual(page.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )
                        scroll_calls = page.evaluate("() => window.__scrollCalls")
                        self.assertTrue(
                            any(
                                call["target"] == "main-content"
                                and call["options"] == {"behavior": "smooth", "block": "start"}
                                for call in scroll_calls
                            ),
                            scroll_calls,
                        )

                        # Existing provider switch behavior remains local and unchanged.
                        provider = screen.get_by_label("Job parsing provider", exact=True)
                        model = screen.get_by_label("Job parsing model", exact=True)
                        expect(provider).to_have_value("disabled")
                        expect(model).to_be_disabled()
                        provider.select_option("ollama")
                        expect(model).to_be_enabled()
                        provider.select_option("disabled")
                        expect(model).to_be_disabled()

                        # Keyboard activation also transfers focus into main content.
                        settings_button.focus()
                        page.keyboard.press("Enter")
                        expect(page.locator(".ai-settings-screen")).to_be_visible()
                        self.assertEqual(page.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )
                        page.keyboard.press("Tab")
                        self.assertTrue(page.evaluate("() => !!document.activeElement?.closest('main')"))
                        settings_button.focus()
                        page.keyboard.press("Space")
                        self.assertEqual(page.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )

                        # The route-scoped setup strip starts collapsed; expand it through
                        # normal keyboard activation before using its preserved alias target.
                        continue_setup = page.get_by_role("button", name="Continue setup", exact=True)
                        expect(continue_setup).to_be_visible()
                        continue_setup.focus()
                        page.keyboard.press("Enter")
                        expect(page.get_by_role("list", name="First-run steps")).to_be_visible()
                        open_ai_settings = page.get_by_role("button", name="Open AI settings", exact=True)
                        expect(open_ai_settings).to_be_visible()
                        # Preserved route alias via first-run wizard still lands on the Settings surface.
                        open_ai_settings.click()
                        expect(page.locator(".app-topbar h1")).to_have_text("Choose models by task.")
                        expect(screen.get_by_role("heading", name="AI task & cost settings", exact=True)).to_be_visible()
                        expect(settings_button).to_have_attribute("aria-current", "page")
                        expect(main_nav.get_by_role("button", name="AI Settings", exact=True)).to_have_count(0)
                        expect(page.locator(".sidebar [data-navigation-destination]")).to_have_count(18)

                        # Anchored destinations keep their existing anchor scroll while focus moves to main.
                        page.evaluate("window.__scrollCalls = []")
                        page.get_by_role("navigation", name="Main navigation").get_by_role(
                            "button", name="Documents", exact=True
                        ).click()
                        expect(page.locator(".app-topbar h1")).to_have_text("Review and manage your saved documents.")
                        self.assertEqual(page.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )
                        scroll_calls = page.evaluate("() => window.__scrollCalls")
                        self.assertFalse(
                            any(call["target"] == "main-content" for call in scroll_calls),
                            scroll_calls,
                        )
                        self.assertTrue(any(call["target"] == "documents" for call in scroll_calls), scroll_calls)
                        # Connected shell/content: workspace path and Settings alias helper both work.
                        navigate_to_tab(page, "Profile")
                        expect(page.locator(".app-topbar h1")).to_have_text("Your experience, in your words.")
                        navigate_to_tab(page, "AI Settings")
                        expect(page.locator(".ai-settings-screen")).to_be_visible()
                        expect(page.locator(".app-topbar h1")).to_have_text("Configure workspace settings.")
                        expect(settings_button).to_have_attribute("aria-current", "page")
                        expect(main_nav.get_by_role("button", name="AI Settings", exact=True)).to_have_count(0)
                        desktop.close()

                        # Reduced motion uses instant scrolling for the same focus transfer.
                        reduced = context_for("light", {"width": 1440, "height": 900}, "reduce")
                        reduced_page = open_page(reduced)
                        reduced_page.get_by_role("navigation", name="Main navigation").get_by_role(
                            "button", name="Settings", exact=True
                        ).click()
                        expect(reduced_page.locator(".ai-settings-screen")).to_be_visible()
                        self.assertEqual(reduced_page.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )
                        reduced_calls = reduced_page.evaluate("() => window.__scrollCalls")
                        self.assertTrue(
                            any(
                                call["target"] == "main-content"
                                and call["options"] == {"behavior": "auto", "block": "start"}
                                for call in reduced_calls
                            ),
                            reduced_calls,
                        )
                        reduced.close()

                        # Mobile 390x844: single More-sheet Settings destination, focus and width checks.
                        mobile = context_for("dark", {"width": 390, "height": 844}, "no-preference")
                        phone = open_page(mobile)
                        bottom = phone.locator(".mobile-bottom-nav")
                        more_trigger = bottom.locator("button[aria-expanded]")
                        expect(more_trigger).to_have_attribute("aria-label", "More pages")
                        more_trigger.click()
                        dialog = phone.get_by_role("dialog", name="More pages")
                        expect(dialog).to_be_visible()
                        sheet_destinations = dialog.locator("button.more-sheet-item")
                        expect(sheet_destinations).to_have_count(18)
                        expect(
                            dialog.locator("button.more-sheet-item strong").filter(
                                has_text=re.compile(r"^Settings$")
                            )
                        ).to_have_count(1)
                        expect(
                            dialog.locator("button.more-sheet-item strong").filter(
                                has_text=re.compile(r"^AI Settings$")
                            )
                        ).to_have_count(0)
                        settings_item = dialog.locator("button.more-sheet-item").filter(
                            has=phone.locator("strong", has_text=re.compile(r"^Settings$"))
                        )
                        settings_item.click()
                        expect(phone.locator(".ai-settings-screen")).to_be_visible()
                        expect(phone.locator(".app-topbar h1")).to_have_text("Configure workspace settings.")
                        expect(phone.locator("dialog[open]")).to_have_count(0)
                        self.assertEqual(phone.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )
                        expect(more_trigger).to_have_attribute("aria-label", "More · Settings")
                        widths = phone.evaluate(
                            "() => ({inner: window.innerWidth,"
                            " document: document.documentElement.scrollWidth,"
                            " body: document.body.scrollWidth})"
                        )
                        self.assertLessEqual(widths["document"], widths["inner"], widths)
                        self.assertLessEqual(widths["body"], widths["inner"], widths)
                        more_trigger.click()
                        dialog = phone.get_by_role("dialog", name="More pages")
                        expect(
                            dialog.locator(".current-marker").locator("xpath=..").locator("strong")
                        ).to_have_text("Settings")
                        phone.keyboard.press("Escape")
                        expect(more_trigger).to_be_focused()
                        navigate_to_tab(phone, "Profile")
                        expect(phone.locator(".app-topbar h1")).to_have_text("Your experience, in your words.")
                        navigate_to_tab(phone, "AI Settings")
                        expect(phone.locator(".ai-settings-screen")).to_be_visible()
                        expect(phone.locator(".app-topbar h1")).to_have_text("Configure workspace settings.")
                        expect(phone.locator("dialog[open]")).to_have_count(0)
                        expect(more_trigger).to_have_attribute("aria-label", "More · Settings")
                        self.assertEqual(phone.evaluate(active),
                            {"tag": "main", "id": "main-content", "insideMain": True}
                        )
                        navigate_to_tab(phone, "Settings")
                        expect(phone.locator(".ai-settings-screen")).to_be_visible()
                        expect(phone.locator(".app-topbar h1")).to_have_text("Configure workspace settings.")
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
