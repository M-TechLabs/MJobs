"""Mounted 390px light/dark and desktop coverage for the Profile management layout."""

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
from cli.ui_navigation import navigate_to_tab


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "synthetic-profile-layout-67"
NAV_ITEMS = [
    ("Career facts", "profile-facts"),
    ("Answers", "profile-answers"),
    ("Resumes", "profile-resumes"),
    ("Contact", "profile-contact"),
    ("Preferences", "profile-preferences"),
    ("Data & backup", "profile-data"),
]


@unittest.skipUnless((ROOT / "apps/web/dist/index.html").is_file(),
                     "Build apps/web before browser acceptance")
class ProfileManagementLayout67BrowserTests(unittest.TestCase):
    def _open(self, browser, origin, *, theme, viewport, reduced_motion="no-preference"):
        context = browser.new_context(
            viewport=viewport, device_scale_factor=1, reduced_motion=reduced_motion,
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', %r);"
            "localStorage.setItem('mjobs-theme', %r);"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:' + %r, '1');"
            % (PROFILE_ID, theme, PROFILE_ID)
        )
        external_requests = []

        def local_only(route):
            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                external_requests.append(route.request.url)
                route.abort()
            else:
                route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(origin, wait_until="domcontentloaded")
        navigate_to_tab(page, "Profile")
        page.wait_for_selector(".profile-ledger", timeout=15000)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(250)
        return context, page, page_errors, external_requests

    def _nav_box(self, page, label):
        return page.evaluate(
            """label => {
              const button = [...document.querySelectorAll('.profile-section-nav button')]
                .find(candidate => candidate.textContent.trim() === label);
              if (!button) return null;
              const rect = button.getBoundingClientRect();
              const x = rect.left + rect.width / 2;
              const y = rect.top + rect.height / 2;
              const hit = document.elementFromPoint(x, y);
              return {
                x, y, top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right,
                width: rect.width, height: rect.height,
                hitsSelf: !!hit && hit.closest('button') === button,
                hitLabel: hit?.closest('button')?.textContent?.trim() || null,
              };
            }""",
            label,
        )

    def _click_nav_at_initial_view(self, page, label):
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_function(
            """label => {
              const button = [...document.querySelectorAll('.profile-section-nav button')]
                .find(candidate => candidate.textContent.trim() === label);
              if (!button) return false;
              const rect = button.getBoundingClientRect();
              const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
              return window.scrollY === 0 && hit && hit.closest('button') === button;
            }""",
            arg=label,
            timeout=5000,
        )
        box = self._nav_box(page, label)
        self.assertTrue(box["hitsSelf"], f"{label} nav button is not hit-testable: {box}")
        page.mouse.click(box["x"], box["y"])

    def _assert_settled_section(self, page, label, target_id):
        expect(page.locator(f"#{target_id}")).to_be_focused(timeout=3000)
        expect(page.locator('.profile-section-nav button[aria-current="location"]')).to_have_text(label, timeout=3000)
        page.wait_for_function(
            """id => {
              const header = document.querySelector('.app-topbar')?.getBoundingClientRect();
              const section = document.getElementById(id)?.getBoundingClientRect();
              if (!header || !section) return false;
              const expected = header.bottom + 16;
              return section.top >= header.bottom && Math.abs(section.top - expected) <= 6;
            }""",
            arg=target_id,
            timeout=5000,
        )
        page.wait_for_timeout(150)
        geometry = page.evaluate(
            """id => {
              const header = document.querySelector('.app-topbar').getBoundingClientRect();
              const section = document.getElementById(id);
              const rect = section.getBoundingClientRect();
              const heading = section.querySelector('h2, h3')?.getBoundingClientRect();
              const active = document.querySelectorAll('.profile-section-nav button[aria-current="location"]');
              return {
                headerBottom: header.bottom,
                sectionTop: rect.top,
                headingTop: heading?.top ?? null,
                activeCount: active.length,
                activeLabel: active[0]?.textContent?.trim() || null,
                focusedId: document.activeElement?.id || null,
              };
            }""",
            target_id,
        )
        self.assertGreaterEqual(geometry["sectionTop"], geometry["headerBottom"] - 1, geometry)
        self.assertLessEqual(geometry["sectionTop"], geometry["headerBottom"] + 80, geometry)
        if geometry["headingTop"] is not None:
            self.assertGreaterEqual(geometry["headingTop"], geometry["headerBottom"] - 1, geometry)
        self.assertEqual(geometry["activeCount"], 1, geometry)
        self.assertEqual(geometry["activeLabel"], label, geometry)
        self.assertEqual(geometry["focusedId"], target_id, geometry)

    def _exercise_mobile_theme(self, browser, origin, theme):
        context, page, page_errors, external_requests = self._open(
            browser, origin, theme=theme, viewport={"width": 390, "height": 844},
        )
        try:
            self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(150)
            initial = page.evaluate(
                """() => {
                  const bottom = document.querySelector('.mobile-bottom-nav')?.getBoundingClientRect();
                  const nav = document.querySelector('.profile-section-nav')?.getBoundingClientRect();
                  const buttons = [...document.querySelectorAll('.profile-section-nav button')].map(button => {
                    const rect = button.getBoundingClientRect();
                    const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
                    return {
                      label: button.textContent.trim(),
                      top: rect.top, bottom: rect.bottom, height: rect.height,
                      hitsSelf: !!hit && hit.closest('button') === button,
                      hitLabel: hit?.closest('button')?.textContent?.trim() || null,
                    };
                  });
                  return {
                    scrollY: window.scrollY,
                    navTop: nav?.top, navBottom: nav?.bottom,
                    bottomNavTop: bottom?.top,
                    buttons,
                  };
                }"""
            )
            self.assertEqual(initial["scrollY"], 0, initial)
            self.assertIsNotNone(initial["bottomNavTop"], "mobile bottom nav must be mounted")
            self.assertIsNotNone(initial["navBottom"], "profile section nav must be mounted")
            self.assertLessEqual(initial["navBottom"], initial["bottomNavTop"],
                                 f"section nav overlaps fixed bottom nav at initial view: {initial}")
            self.assertEqual([button["label"] for button in initial["buttons"]],
                             [label for label, _ in NAV_ITEMS])
            for button in initial["buttons"]:
                self.assertTrue(button["hitsSelf"],
                                f"{theme}: {button['label']} covered at initial view: {button}")
                self.assertGreaterEqual(button["height"], 44, button)
                self.assertLessEqual(button["bottom"], initial["bottomNavTop"], button)

            for label, target_id in NAV_ITEMS:
                self._click_nav_at_initial_view(page, label)
                self._assert_settled_section(page, label, target_id)

            # Reduced motion keeps the same focus, active marker and sticky clearance.
            page.emulate_media(reduced_motion="reduce")
            self._click_nav_at_initial_view(page, "Resumes")
            self._assert_settled_section(page, "Resumes", "profile-resumes")
            page.emulate_media(reduced_motion="no-preference")

            # Keyboard focus ring and Enter activation.
            page.evaluate("window.scrollTo(0, 0)")
            page.locator(".profile-ledger button", has_text="Save profile").focus()
            focused_nav = None
            for _ in range(4):
                page.keyboard.press("Tab")
                candidate = page.evaluate(
                    """() => {
                      const active = document.activeElement;
                      if (!active || !active.matches('.profile-section-nav button')) return null;
                      const style = getComputedStyle(active);
                      return {
                        label: active.textContent.trim(),
                        outlineStyle: style.outlineStyle,
                        outlineWidth: style.outlineWidth,
                      };
                    }"""
                )
                if candidate:
                    focused_nav = candidate
                    break
            self.assertIsNotNone(focused_nav, "keyboard Tab did not reach the profile section nav")
            self.assertEqual(focused_nav["outlineStyle"], "solid", focused_nav)
            self.assertEqual(focused_nav["outlineWidth"], "3px", focused_nav)
            focused_label = focused_nav["label"]
            focused_target = dict(NAV_ITEMS)[focused_label]
            page.keyboard.press("Enter")
            self._assert_settled_section(page, focused_label, focused_target)

            self.assertEqual(page_errors, [])
            self.assertEqual(external_requests, [])
        finally:
            context.close()

    def test_mobile_profile_nav_hit_testing_active_section_keyboard_and_clearance(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-profile-layout-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'profiles.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile({
                **PROFILE,
                "id": PROFILE_ID,
                "name": "Synthetic Layout Profile",
                "email": "synthetic@example.invalid",
            })
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, origin, root, "redis://127.0.0.1:1/0",
                             operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated profile API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for theme in ("light", "dark"):
                            self._exercise_mobile_theme(browser, origin, theme)
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

    def test_desktop_profile_management_layout_save_privacy_and_sticky_rail_preserved(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-profile-layout-desktop-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'profiles.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile({
                **PROFILE,
                "id": PROFILE_ID,
                "name": "Synthetic Layout Profile",
                "email": "synthetic@example.invalid",
            })
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, origin, root, "redis://127.0.0.1:1/0",
                             operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated profile API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context, page, page_errors, external_requests = self._open(
                            browser, origin, theme="light", viewport={"width": 1440, "height": 900},
                        )
                        try:
                            layout = page.evaluate(
                                """() => {
                                  const rail = document.querySelector('.profile-management-rail').getBoundingClientRect();
                                  const main = document.querySelector('.profile-management-main').getBoundingClientRect();
                                  const saves = [...document.querySelectorAll('.profile-ledger button')]
                                    .filter(button => button.textContent.trim() === 'Save profile');
                                  const nav = [...document.querySelectorAll('.profile-section-nav button')]
                                    .map(button => ({ label: button.textContent.trim(),
                                                      top: Math.round(button.getBoundingClientRect().top) }));
                                  return {
                                    railRight: rail.right, mainLeft: main.left,
                                    saveCount: saves.length,
                                    saveForm: saves[0]?.getAttribute('form') || null,
                                    nav,
                                  };
                                }"""
                            )
                            self.assertEqual(layout["saveCount"], 1, layout)
                            self.assertEqual(layout["saveForm"], "profile-editor-form", layout)
                            self.assertLess(layout["railRight"], layout["mainLeft"], layout)
                            self.assertGreater(layout["nav"][1]["top"], layout["nav"][0]["top"], layout)
                            self.assertEqual(page.locator('#profile-editor-form').count(), 1)
                            expect(page.get_by_text(
                                "Resume contact details are included only when you select that option.",
                                exact=False,
                            )).to_have_count(1)
                            self.assertEqual(page.locator("#profile-resumes input[type=file]").count(), 1)
                            self.assertEqual(page.locator("#profile-data input[type=file]#profile-restore-file").count(), 1)
                            page.evaluate("window.scrollTo(0, 1200)")
                            page.wait_for_timeout(200)
                            rail_top = page.locator(".profile-management-rail-inner").bounding_box()["y"]
                            self.assertGreaterEqual(rail_top, 0)
                            self.assertLessEqual(rail_top, 32)

                            box = self._nav_box(page, "Contact")
                            self.assertTrue(box["hitsSelf"], box)
                            page.mouse.click(box["x"], box["y"])
                            expect(page.locator("#profile-contact")).to_be_focused(timeout=3000)
                            expect(page.locator('.profile-section-nav button[aria-current="location"]')).to_have_text(
                                "Contact", timeout=3000)
                            page.wait_for_timeout(250)
                            expect(page.locator('.profile-section-nav button[aria-current="location"]')).to_have_text(
                                "Contact")

                            page.get_by_label("Full name", exact=True).fill("Synthetic Layout Profile Edited")
                            expect(page.locator(".profile-status-row")).to_contain_text("Unsaved changes")
                            with page.expect_response(lambda response:
                                    response.request.method == "PUT" and response.url == origin + "/profiles") as saved:
                                page.locator(".profile-ledger button", has_text="Save profile").click()
                            self.assertEqual(saved.value.status, 200)
                            expect(page.locator(".profile-status-row")).to_contain_text("Saved profile")
                            self.assertEqual(store.profile(PROFILE_ID)["name"], "Synthetic Layout Profile Edited")
                            self.assertEqual(page_errors, [])
                            self.assertEqual(external_requests, [])
                        finally:
                            context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

    def test_narrow_320_profile_tab_shift_tab_rings_and_hit_targets_clear_fixed_nav(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-profile-layout-320-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'profiles.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile({
                **PROFILE,
                "id": PROFILE_ID,
                "name": "Synthetic Layout Profile",
                "email": "synthetic@example.invalid",
            })
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, origin, root, "redis://127.0.0.1:1/0",
                             operation_mode="FIXTURE")
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated profile API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for height in (800, 844):
                            for theme in ("dark", "light"):
                                self._exercise_narrow_320(browser, origin, height, theme)
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

    def _exercise_narrow_320(self, browser, origin, height, theme):
        context, page, page_errors, external_requests = self._open(
            browser, origin, theme=theme, viewport={"width": 320, "height": height},
            reduced_motion="reduce",
        )
        try:
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(120)
            baseline = page.evaluate(
                """() => {
                  const bottom = document.querySelector('.mobile-bottom-nav')?.getBoundingClientRect();
                  const nav = document.querySelector('.profile-section-nav')?.getBoundingClientRect();
                  return {
                    scrollY: window.scrollY,
                    bottomNavTop: bottom?.top ?? null,
                    navTop: nav?.top ?? null,
                    navBottom: nav?.bottom ?? null,
                    reduced: matchMedia('(prefers-reduced-motion: reduce)').matches,
                    overflowX: document.documentElement.scrollWidth - window.innerWidth,
                    safetyVisible: !!document.querySelector('.persistent-safety')
                      && document.querySelector('.persistent-safety').getBoundingClientRect().height > 0,
                    safetyText: document.querySelector('.persistent-safety')?.innerText || '',
                    saveCount: [...document.querySelectorAll('.profile-ledger button')]
                      .filter(button => button.textContent.trim() === 'Save profile').length,
                    saveForm: [...document.querySelectorAll('.profile-ledger button')]
                      .find(button => button.textContent.trim() === 'Save profile')?.getAttribute('form') || null,
                    restoreInputs: document.querySelectorAll('#profile-data input[type=file]#profile-restore-file').length,
                    settingsImportInputs: document.querySelectorAll('#profile-data input[type=file]#settings-import-file').length,
                    resumeInputs: document.querySelectorAll('#profile-resumes input[type=file]').length,
                    hasSettingsTransfer: (document.querySelector('#profile-data')?.innerText || '').includes('Settings transfer'),
                    hasDataExport: (document.querySelector('#profile-data')?.innerText || '').includes('Data export'),
                    actionLabels: [...document.querySelectorAll('#profile-data button')]
                      .map(button => button.textContent.trim()),
                    privacyCopy: document.body.innerText.includes(
                      'Resume contact details are included only when you select that option.'),
                  };
                }"""
            )
            self.assertEqual(baseline["scrollY"], 0, baseline)
            self.assertTrue(baseline["reduced"], baseline)
            self.assertEqual(baseline["overflowX"], 0, baseline)
            self.assertIsNotNone(baseline["bottomNavTop"], baseline)
            self.assertIsNotNone(baseline["navBottom"], baseline)
            self.assertLessEqual(baseline["navBottom"], baseline["bottomNavTop"],
                                 f"320x{height} {theme}: section nav extends behind fixed nav: {baseline}")
            self.assertTrue(baseline["safetyVisible"], baseline)
            self.assertIn("Manual review only", baseline["safetyText"])
            self.assertIn("External submission OFF", baseline["safetyText"])
            self.assertEqual(baseline["saveCount"], 1, baseline)
            self.assertEqual(baseline["saveForm"], "profile-editor-form", baseline)
            self.assertEqual(baseline["restoreInputs"], 1, baseline)
            self.assertEqual(baseline["settingsImportInputs"], 1, baseline)
            self.assertEqual(baseline["resumeInputs"], 1, baseline)
            self.assertTrue(baseline["hasSettingsTransfer"], baseline)
            self.assertTrue(baseline["hasDataExport"], baseline)
            for action in ["Download settings JSON", "Download profile JSON", "Download complete backup"]:
                self.assertIn(action, baseline["actionLabels"], baseline)
            self.assertTrue(baseline["privacyCopy"], baseline)

            page.locator(".profile-ledger button", has_text="Save profile").focus()
            page.keyboard.press("Tab")
            page.wait_for_timeout(80)
            forward = []
            for label, _ in NAV_ITEMS:
                if label != "Career facts":
                    page.keyboard.press("Tab")
                page.wait_for_timeout(80)
                forward.append(
                    page.evaluate(
                        """() => {
                          const active = document.activeElement;
                          const r = active.getBoundingClientRect();
                          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                          const style = getComputedStyle(active);
                          const bottom = document.querySelector('.mobile-bottom-nav').getBoundingClientRect();
                          return {
                            label: active.textContent.trim(),
                            isNavButton: active.matches('.profile-section-nav button'),
                            outlineStyle: style.outlineStyle,
                            outlineWidth: style.outlineWidth,
                            outlineColor: style.outlineColor,
                            top: r.top, bottom: r.bottom, height: r.height,
                            hitsSelf: !!hit && hit.closest('button') === active,
                            hitLabel: hit?.closest('button')?.textContent?.trim() || null,
                            bottomNavTop: bottom.top,
                            clearance: bottom.top - r.bottom,
                            scrollY: window.scrollY,
                          };
                        }"""
                    )
                )
            for (label, _), state in zip(NAV_ITEMS, forward):
                self.assertEqual(state["label"], label, state)
                self.assertTrue(state["isNavButton"], state)
                self.assertEqual(state["outlineStyle"], "solid", state)
                self.assertEqual(state["outlineWidth"], "3px", state)
                self.assertNotEqual(state["outlineColor"], "rgba(0, 0, 0, 0)", state)
                self.assertTrue(state["hitsSelf"], state)
                self.assertGreaterEqual(state["height"], 44, state)
                self.assertLessEqual(state["bottom"], state["bottomNavTop"], state)
                self.assertGreater(state["clearance"], 5, state)
                self.assertGreaterEqual(state["top"], 0, state)
            self.assertEqual(page.locator('.profile-section-nav button[aria-current="location"]').inner_text(),
                             "Career facts")

            page.keyboard.press("Enter")
            expect(page.locator("#profile-data")).to_be_focused(timeout=3000)
            expect(page.locator('.profile-section-nav button[aria-current="location"]')).to_have_text(
                "Data & backup", timeout=3000)
            page.wait_for_function(
                """() => {
                  const header = document.querySelector('.app-topbar').getBoundingClientRect();
                  const target = document.getElementById('profile-data').getBoundingClientRect();
                  return target.top >= header.bottom && target.top <= header.bottom + 80;
                }""",
                timeout=3000,
            )

            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(120)
            page.locator(".profile-section-nav button", has_text="Data & backup").focus()
            page.wait_for_timeout(60)
            reverse = []
            for label in ["Preferences", "Contact", "Resumes", "Answers", "Career facts"]:
                page.keyboard.press("Shift+Tab")
                page.wait_for_timeout(80)
                reverse.append(
                    page.evaluate(
                        """() => {
                          const active = document.activeElement;
                          const r = active.getBoundingClientRect();
                          const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                          const style = getComputedStyle(active);
                          const bottom = document.querySelector('.mobile-bottom-nav').getBoundingClientRect();
                          return {
                            label: active.textContent.trim(),
                            outlineStyle: style.outlineStyle,
                            outlineWidth: style.outlineWidth,
                            hitsSelf: !!hit && hit.closest('button') === active,
                            top: r.top, bottom: r.bottom,
                            bottomNavTop: bottom.top,
                            scrollY: window.scrollY,
                          };
                        }"""
                    )
                )
            self.assertEqual([state["label"] for state in reverse],
                             ["Preferences", "Contact", "Resumes", "Answers", "Career facts"])
            for state in reverse:
                self.assertEqual(state["outlineStyle"], "solid", state)
                self.assertEqual(state["outlineWidth"], "3px", state)
                self.assertTrue(state["hitsSelf"], state)
                self.assertLessEqual(state["bottom"], state["bottomNavTop"], state)
                self.assertGreaterEqual(state["top"], 0, state)

            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(100)
            box = self._nav_box(page, "Data & backup")
            self.assertTrue(box["hitsSelf"], box)
            page.mouse.click(box["x"], box["y"])
            expect(page.locator("#profile-data")).to_be_focused(timeout=3000)
            expect(page.locator('.profile-section-nav button[aria-current="location"]')).to_have_text(
                "Data & backup", timeout=3000)
            page.evaluate("window.scrollTo(0, 300)")
            page.wait_for_timeout(150)
            scrolled_box = self._nav_box(page, "Data & backup")
            self.assertTrue(scrolled_box["hitsSelf"], scrolled_box)
            self.assertEqual(page_errors, [])
            self.assertEqual(external_requests, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
