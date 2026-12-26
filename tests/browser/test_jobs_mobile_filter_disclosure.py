"""Focused headless regression for the narrow Jobs filter-sheet disclosure lifecycle.

Clearing the only active Role title (or any group field) must keep that open
group mounted and focused so the replacement lands in the same input. Group
openness is seeded from active filters only when the sheet opens.
"""
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class JobsMobileFilterDisclosureBrowserTests(unittest.TestCase):
    def test_clear_only_role_title_preserves_open_group_and_focus_at_390_reduced_motion(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-mobile-disclosure-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(dict(PROFILE))
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated mobile-disclosure API did not start")
                    time.sleep(0.02)

                external = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context(
                        viewport={"width": 390, "height": 844}, reduced_motion="reduce")

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route("**/*", local_only)
                    context.add_init_script("localStorage.setItem('mjobs-profile', 'fixture')")
                    page = context.new_page()
                    page.set_default_timeout(8000)
                    page.goto(origin, wait_until="domcontentloaded")
                    expect(page.get_by_label("Active profile", exact=True)).to_have_value("fixture")
                    self.assertTrue(page.evaluate(
                        "matchMedia('(prefers-reduced-motion: reduce)').matches"))
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

                    trigger = page.locator(".jobs-filters-trigger")
                    trigger.click()
                    dialog = page.get_by_role("dialog", name="Filters")
                    expect(dialog).to_be_visible()
                    groups = dialog.locator("details.jobs-filter-sheet-group")
                    expect(groups).to_have_count(3)
                    role_group = groups.nth(0)
                    expect(role_group).not_to_have_attribute("open", "")

                    # Open the Role group with the keyboard; reduced motion removes its reveal.
                    summary = role_group.locator("summary")
                    summary.focus()
                    page.keyboard.press("Enter")
                    expect(role_group).to_have_attribute("open", "")
                    self.assertEqual(
                        role_group.locator(".jobs-filter-group-fields").evaluate(
                            "el => getComputedStyle(el).animationName"), "none")
                    self.assertEqual(
                        role_group.locator(".jobs-filter-sheet-chevron").evaluate(
                            "el => getComputedStyle(el).transitionDuration"), "0s")

                    field = dialog.get_by_label("Job title", exact=True)
                    expect(field).to_be_visible()
                    field.focus()
                    field.fill("Python")
                    expect(role_group.locator("summary")).to_contain_text("1 active")
                    expect(field).to_be_focused()
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

                    # Clear the only active Role title: the open disclosure and input focus stay.
                    field.fill("")
                    expect(role_group).to_have_attribute("open", "")
                    expect(field).to_be_focused()
                    expect(field).to_have_value("")
                    expect(role_group.locator("summary")).not_to_contain_text("active")
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

                    # The replacement is typed into the same still-focused input.
                    page.keyboard.type("Engineer")
                    expect(field).to_have_value("Engineer")
                    expect(field).to_be_focused()
                    expect(role_group).to_have_attribute("open", "")
                    expect(role_group.locator("summary")).to_contain_text("1 active")

                    # Closing and reopening seeds the open group from the active filter.
                    dialog.get_by_role("button", name="Show results", exact=True).click()
                    expect(dialog).to_have_count(0)
                    expect(trigger).to_be_focused()
                    trigger.click()
                    dialog = page.get_by_role("dialog", name="Filters")
                    role_group = dialog.locator("details.jobs-filter-sheet-group").nth(0)
                    expect(role_group).to_have_attribute("open", "")
                    field = dialog.get_by_label("Job title", exact=True)
                    expect(field).to_have_value("Engineer")
                    expect(role_group.locator("summary")).to_contain_text("1 active")

                    # Clear again while open, then reopen with no active filters: seeded closed.
                    field.focus()
                    field.fill("")
                    expect(role_group).to_have_attribute("open", "")
                    expect(field).to_be_focused()
                    dialog.get_by_role("button", name="Show results", exact=True).click()
                    expect(dialog).to_have_count(0)
                    trigger.click()
                    dialog = page.get_by_role("dialog", name="Filters")
                    groups = dialog.locator("details.jobs-filter-sheet-group")
                    expect(groups.nth(0)).not_to_have_attribute("open", "")
                    expect(groups.nth(1)).not_to_have_attribute("open", "")
                    expect(groups.nth(2)).not_to_have_attribute("open", "")
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
                    page.keyboard.press("Escape")
                    expect(dialog).to_have_count(0)
                    expect(trigger).to_be_focused()
                    self.assertEqual(external, [])
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated mobile-disclosure API did not stop")


if __name__ == "__main__":
    unittest.main()
