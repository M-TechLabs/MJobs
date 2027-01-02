"""Controlled open-state coverage for the mobile shell Appearance control (item 67)."""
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
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]

STATE_JS = r"""
() => {
  const rect = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return {left:r.left, right:r.right, top:r.top, bottom:r.bottom, width:r.width,
            height:r.height, display:s.display, transitionDuration:s.transitionDuration,
            animationName:s.animationName};
  };
  const overlap = (a, b) => {
    if (!a || !b || a.width <= 0 || b.width <= 0 || a.height <= 0 || b.height <= 0) return null;
    const width = Math.min(a.right, b.right) - Math.max(a.left, b.left);
    const height = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
    return width > 0 && height > 0 ? {width, height} : null;
  };
  const visibleAt = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const points = [[r.left + r.width/2, r.top + r.height/2], [r.left + 3, r.top + 3]];
    return points.every(([x, y]) => {
      const hit = document.elementFromPoint(x, y);
      return Boolean(hit && (hit === el || el.contains(hit) || hit.contains(el)));
    });
  };
  const wrapper = document.querySelector('.app-topbar .mobile-utilities');
  const disclosure = document.querySelector('.app-topbar .mobile-utilities-disclosure');
  const summary = document.querySelector('.app-topbar .mobile-utilities summary');
  const menu = document.querySelector('.app-topbar .mobile-utilities .mobile-utilities-menu');
  const safety = document.querySelector('.app-topbar .persistent-safety');
  const strong = safety?.querySelector('strong');
  const small = safety?.querySelector('small');
  const language = document.querySelector('.app-topbar .profile-switch > .documents-language-control');
  const topbar = document.querySelector('.app-topbar');
  const profileSwitch = document.querySelector('.app-topbar .profile-switch');
  const resumeEl = [...document.querySelectorAll('main button')].find(
    button => /Resume first-run setup/.test(button.textContent || ''));
  const active = document.activeElement;
  const shellOverflowers = [...document.querySelectorAll('.app-topbar *')].map(el => {
    const r = el.getBoundingClientRect();
    if (r.right > innerWidth + 1 || r.left < -1) {
      return {tag:el.tagName, cls:typeof el.className==='string'?el.className:'',
              left:r.left, right:r.right, width:r.width};
    }
    return null;
  }).filter(Boolean);
  return {
    scrollY: window.scrollY,
    innerHeight,
    scrollWidth: document.documentElement.scrollWidth,
    reducedMotion: matchMedia('(prefers-reduced-motion: reduce)').matches,
    scrollBehavior: getComputedStyle(document.documentElement).scrollBehavior,
    open: wrapper ? wrapper.getAttribute('data-open') === 'true' : null,
    detailsOpen: disclosure ? disclosure.hasAttribute('open') : null,
    menuVisible: menu ? getComputedStyle(menu).display !== 'none' && menu.getBoundingClientRect().width > 0 : false,
    menu: rect(menu), safety: rect(safety), strong: rect(strong), small: rect(small),
    language: rect(language), topbar: rect(topbar), summary: rect(summary),
    resume: rect(resumeEl), resumeVisible: visibleAt(resumeEl),
    topbarPosition: topbar ? getComputedStyle(topbar).position : null,
    strongVisible: visibleAt(strong), smallVisible: visibleAt(small),
    safetyText: safety ? safety.innerText.replace(/\s+/g, ' ').trim() : '',
    menuOverlapsSafety: overlap(rect(menu), rect(safety)),
    menuOverlapsStrong: overlap(rect(menu), rect(strong)),
    menuOverlapsSmall: overlap(rect(menu), rect(small)),
    menuOverlapsSummary: overlap(rect(menu), rect(summary)),
    menuOverlapsLanguage: overlap(rect(menu), rect(language)),
    gridTemplateColumns: profileSwitch ? getComputedStyle(profileSwitch).gridTemplateColumns : null,
    shellOverflowers,
    menuTransitionDuration: menu ? getComputedStyle(menu).transitionDuration : null,
    menuAnimationName: menu ? getComputedStyle(menu).animationName : null,
    active: active ? {
      tag: active.tagName,
      id: active.id,
      text: (active.innerText || active.getAttribute('aria-label') || '').trim().slice(0, 120),
      rect: rect(active),
      insideMenu: Boolean(menu && menu.contains(active)),
      visible: visibleAt(active),
    } : null,
  };
}
"""


def navigate(page, tab):
    trigger = page.locator("nav.mobile-bottom-nav button[aria-expanded]")
    if trigger.get_attribute("aria-expanded") != "true":
        trigger.click()
    page.get_by_role("dialog", name="More pages").locator(
        f'button.more-sheet-item:has(strong:text-is("{tab}"))'
    ).click()
    page.wait_for_timeout(150)


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class MobileShellAppearanceBrowserTests(unittest.TestCase):
    def _seed_store(self, root):
        store = Store(f"sqlite:///{(root / 'shell-open.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(dict(PROFILE))
        save_resume(
            store, root, PROFILE["id"], "synthetic-shell-cv.txt", "text/plain",
            b"Synthetic shell fixture resume for layout checks.\n",
            document_kind="BASE_RESUME", label="Synthetic shell resume",
        )
        return store

    def test_open_appearance_preserves_status_lines_and_keyboard_focus(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-shell-open-") as directory:
            root = Path(directory)
            store = self._seed_store(root)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="PERSONAL"),
                log_level="error",
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external = []
            page_errors = []
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated shell API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for scheme in ("light", "dark"):
                            for width, height in ((390, 844), (320, 720)):
                                context = browser.new_context(
                                    color_scheme=scheme,
                                    viewport={"width": width, "height": height},
                                    reduced_motion="reduce",
                                )

                                def local_only(route):
                                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                        external.append(route.request.url)
                                        route.abort()
                                    else:
                                        route.continue_()

                                context.route("**/*", local_only)
                                context.add_init_script(
                                    "localStorage.setItem('mjobs-profile', 'fixture');"
                                    f"localStorage.setItem('mjobs-theme', '{scheme}');"
                                )
                                page = context.new_page()
                                page.set_default_timeout(8000)
                                page.on("pageerror", lambda err: page_errors.append(str(err)))
                                page.goto(origin, wait_until="domcontentloaded")
                                self.assertTrue(page.evaluate(
                                    "matchMedia('(prefers-reduced-motion: reduce)').matches"))
                                for tab in ("Jobs", "Applications", "Documents", "Settings"):
                                    with self.subTest(scheme=scheme, width=width, tab=tab):
                                        navigate(page, tab)
                                        closed = page.evaluate(STATE_JS)
                                        self.assertFalse(closed["open"])
                                        self.assertFalse(closed["menuVisible"])
                                        self.assertEqual(
                                            closed["safetyText"],
                                            "Manual review only External submission OFF",
                                        )
                                        self.assertIsNone(closed["menuOverlapsSafety"])
                                        summary = page.locator('.app-topbar .mobile-utilities summary')
                                        summary.focus()
                                        page.keyboard.press("Enter")
                                        expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                        opened = page.evaluate(STATE_JS)
                                        self.assertTrue(opened["open"])
                                        self.assertTrue(opened["detailsOpen"])
                                        self.assertTrue(opened["strongVisible"], opened["safety"])
                                        self.assertTrue(opened["smallVisible"], opened["safety"])
                                        self.assertIsNone(opened["menuOverlapsSafety"])
                                        self.assertIsNone(opened["menuOverlapsStrong"])
                                        self.assertIsNone(opened["menuOverlapsSmall"])
                                        self.assertIsNone(opened["menuOverlapsSummary"])
                                        self.assertIsNone(opened["menuOverlapsLanguage"])
                                        self.assertGreaterEqual(opened["menu"]["left"], -0.5)
                                        self.assertLessEqual(opened["menu"]["right"], width + 0.5)
                                        self.assertEqual(
                                            opened["gridTemplateColumns"],
                                            closed["gridTemplateColumns"],
                                        )
                                        self.assertEqual(opened["shellOverflowers"], [])
                                        self.assertEqual(opened["scrollBehavior"], "auto")
                                        self.assertEqual(opened["menuAnimationName"], "none")
                                        for part in opened["menuTransitionDuration"].split(","):
                                            self.assertLessEqual(
                                                float(part.strip().removesuffix("s")), 0.001)
                                        if tab != "Documents":
                                            self.assertLessEqual(opened["scrollWidth"], width)
                                        page.keyboard.press("Tab")
                                        focused = page.evaluate(STATE_JS)
                                        self.assertEqual(focused["active"]["id"], "workspace-theme-mobile")
                                        self.assertTrue(focused["open"])
                                        page.keyboard.press("Escape")
                                        escaped = page.evaluate(STATE_JS)
                                        self.assertFalse(escaped["open"])
                                        self.assertFalse(escaped["menuVisible"])
                                        self.assertEqual(escaped["active"]["tag"], "SUMMARY")
                                        page.keyboard.press("Enter")
                                        expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                        page.keyboard.press("Tab")
                                        page.keyboard.press("Tab")
                                        left = page.evaluate(STATE_JS)
                                        self.assertFalse(left["open"])
                                        self.assertFalse(left["menuVisible"])
                                        self.assertFalse(left["active"]["insideMenu"])
                                        self.assertTrue(left["active"]["visible"], left["active"])
                                        self.assertGreaterEqual(
                                            left["active"]["rect"]["top"],
                                            left["topbar"]["bottom"] - 1,
                                        )
                                        page.locator('.app-topbar .mobile-utilities summary').focus()
                                        page.keyboard.press("Enter")
                                        expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                        page.mouse.click(width - 8, min(height - 80, 420))
                                        outside = page.evaluate(STATE_JS)
                                        self.assertFalse(outside["open"])
                                        self.assertFalse(outside["menuVisible"])

                                # Deferred setup: the Resume target after Tab from the
                                # open Appearance menu must stay visible and uncovered.
                                page.goto(origin, wait_until="domcontentloaded")
                                navigate(page, "Jobs")
                                setup = page.get_by_role("region", name="First-run setup")
                                expect(setup).to_be_visible()
                                setup.get_by_role(
                                    "button", name="Set up later", exact=True).click()
                                resume = page.get_by_role(
                                    "button", name="Resume first-run setup")
                                expect(resume).to_be_visible()
                                page.wait_for_timeout(150)
                                summary = page.locator('.app-topbar .mobile-utilities summary')
                                summary.focus()
                                page.keyboard.press("Enter")
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                opened = page.evaluate(STATE_JS)
                                self.assertTrue(opened["strongVisible"])
                                self.assertTrue(opened["smallVisible"])
                                page.keyboard.press("Tab")
                                page.keyboard.press("Tab")
                                deferred = page.evaluate(STATE_JS)
                                self.assertFalse(deferred["open"])
                                self.assertFalse(deferred["menuVisible"])
                                self.assertIn("Resume first-run setup", deferred["active"]["text"])
                                self.assertTrue(deferred["active"]["visible"])
                                self.assertGreaterEqual(
                                    deferred["active"]["rect"]["top"],
                                    deferred["topbar"]["bottom"] - 1,
                                )
                                context.close()

                        for scheme in ("light", "dark"):
                            context = browser.new_context(
                                color_scheme=scheme,
                                viewport={"width": 1440, "height": 900},
                                reduced_motion="reduce",
                            )
                            context.route(
                                "**/*",
                                lambda route: route.continue_()
                                if urlsplit(route.request.url).netloc == urlsplit(origin).netloc
                                else (external.append(route.request.url), route.abort()),
                            )
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile', 'fixture');"
                                f"localStorage.setItem('mjobs-theme', '{scheme}');"
                            )
                            page = context.new_page()
                            page.goto(origin, wait_until="domcontentloaded")
                            desktop = page.evaluate(STATE_JS)
                            self.assertEqual(desktop["scrollWidth"], 1440)
                            self.assertFalse(desktop["menuVisible"])
                            self.assertEqual(
                                desktop["safetyText"],
                                "Manual review only External submission OFF",
                            )
                            self.assertEqual(desktop["shellOverflowers"], [])
                            expect(page.locator(
                                '.desktop-appearance select#workspace-theme')).to_be_visible()
                            expect(page.locator('.mobile-utilities')).to_be_hidden()
                            context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])
            self.assertFalse(thread.is_alive(), "Isolated shell API leaked")

    def test_sticky_documents_intermediate_scroll_deferred_focus_and_controls(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-shell-sticky-") as directory:
            root = Path(directory)
            store = self._seed_store(root)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="PERSONAL"),
                log_level="error",
            ))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external = []
            page_errors = []
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated sticky shell API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height in ((390, 844), (320, 720)):
                            for reduced in (True, False):
                                context = browser.new_context(
                                    color_scheme="light",
                                    viewport={"width": width, "height": height},
                                    reduced_motion="reduce" if reduced else "no-preference",
                                )

                                def local_only(route):
                                    if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                                        external.append(route.request.url)
                                        route.abort()
                                    else:
                                        route.continue_()

                                context.route("**/*", local_only)
                                context.add_init_script(
                                    "localStorage.setItem('mjobs-profile', 'fixture');"
                                    "localStorage.setItem('mjobs-theme', 'light');"
                                )
                                page = context.new_page()
                                page.set_default_timeout(8000)
                                page.on("pageerror", lambda err: page_errors.append(str(err)))
                                page.goto(origin, wait_until="domcontentloaded")
                                self.assertEqual(
                                    page.evaluate(
                                        "matchMedia('(prefers-reduced-motion: reduce)').matches"),
                                    reduced,
                                )
                                navigate(page, "Documents")
                                setup = page.get_by_role("region", name="First-run setup")
                                expect(setup).to_be_visible()
                                setup.get_by_role(
                                    "button", name="Set up later", exact=True).click()
                                resume = page.get_by_role(
                                    "button", name="Resume first-run setup")
                                expect(resume).to_be_visible()
                                page.evaluate("window.scrollTo(0, 0)")
                                page.wait_for_timeout(100)
                                self.assertEqual(page.evaluate("window.scrollY"), 0)
                                page.mouse.wheel(0, 125)
                                page.wait_for_timeout(150)
                                intermediate = page.evaluate(STATE_JS)
                                self.assertGreater(intermediate["scrollY"], 0)
                                self.assertEqual(intermediate["topbarPosition"], "sticky")
                                # The deferred target starts under the closed sticky header.
                                self.assertLess(
                                    intermediate["resume"]["top"],
                                    intermediate["topbar"]["bottom"],
                                )
                                self.assertFalse(intermediate["resumeVisible"])
                                summary = page.locator('.app-topbar .mobile-utilities summary')
                                box = summary.bounding_box()
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                page.keyboard.press("Tab")
                                page.keyboard.press("Tab")
                                revealed = page.evaluate(STATE_JS)
                                self.assertFalse(revealed["open"])
                                self.assertFalse(revealed["menuVisible"])
                                self.assertIn(
                                    "Resume first-run setup", revealed["active"]["text"])
                                self.assertTrue(revealed["active"]["visible"], revealed["active"])
                                self.assertGreaterEqual(
                                    revealed["active"]["rect"]["top"],
                                    revealed["topbar"]["bottom"] - 1,
                                )
                                self.assertLess(
                                    revealed["scrollY"], intermediate["scrollY"])

                                # Escape restores summary focus without moving scroll.
                                before_escape = page.evaluate(STATE_JS)["scrollY"]
                                box = summary.bounding_box()
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                page.keyboard.press("Escape")
                                escaped = page.evaluate(STATE_JS)
                                self.assertFalse(escaped["open"])
                                self.assertEqual(escaped["active"]["tag"], "SUMMARY")
                                self.assertEqual(escaped["scrollY"], before_escape)

                                # Shift+Tab from the trigger closes into the sticky
                                # header without scrolling; reverse tab inside the
                                # menu remains in the menu.
                                before_shift = page.evaluate(STATE_JS)["scrollY"]
                                box = summary.bounding_box()
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                page.keyboard.press("Tab")
                                page.keyboard.press("Shift+Tab")
                                reverse_inside = page.evaluate(STATE_JS)
                                self.assertTrue(reverse_inside["open"])
                                self.assertEqual(reverse_inside["active"]["tag"], "SUMMARY")
                                page.keyboard.press("Shift+Tab")
                                reverse_outside = page.evaluate(STATE_JS)
                                self.assertFalse(reverse_outside["open"])
                                self.assertNotEqual(reverse_outside["active"]["tag"], "SUMMARY")
                                self.assertLessEqual(
                                    reverse_outside["active"]["rect"]["top"],
                                    reverse_outside["topbar"]["bottom"],
                                )
                                self.assertEqual(reverse_outside["scrollY"], before_shift)

                                # Outside pointer click still dismisses the menu.
                                before_outside = page.evaluate(STATE_JS)["scrollY"]
                                box = summary.bounding_box()
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                page.mouse.click(width - 4, 450)
                                outside = page.evaluate(STATE_JS)
                                self.assertFalse(outside["open"])
                                self.assertFalse(outside["menuVisible"])
                                self.assertEqual(outside["scrollY"], before_outside)

                                # Normal app navigation keeps working after the
                                # deferred focus collapse.
                                trigger = page.locator(
                                    "nav.mobile-bottom-nav button[aria-expanded]")
                                if trigger.get_attribute("aria-expanded") != "true":
                                    trigger.click()
                                page.get_by_role("dialog", name="More pages").locator(
                                    'button.more-sheet-item:has(strong:text-is("Jobs"))'
                                ).click()
                                expect(page.locator("main .jobs-screen")).to_be_visible()
                                self.assertFalse(page.evaluate(STATE_JS)["menuVisible"])

                                # Deep scroll and top scroll both reveal the focused
                                # deferred target after the menu collapses.
                                page.goto(origin, wait_until="domcontentloaded")
                                navigate(page, "Documents")
                                expect(page.get_by_role(
                                    "button", name="Resume first-run setup")).to_be_visible()
                                page.evaluate(
                                    "window.scrollTo(0, Math.min(600, document.documentElement.scrollHeight - innerHeight))")
                                page.wait_for_timeout(150)
                                deep = page.evaluate(STATE_JS)
                                self.assertGreater(deep["scrollY"], intermediate["scrollY"])
                                box = summary.bounding_box()
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                page.keyboard.press("Tab")
                                page.keyboard.press("Tab")
                                deep_revealed = page.evaluate(STATE_JS)
                                self.assertIn(
                                    "Resume first-run setup", deep_revealed["active"]["text"])
                                self.assertTrue(deep_revealed["active"]["visible"])
                                self.assertGreaterEqual(
                                    deep_revealed["active"]["rect"]["top"],
                                    deep_revealed["topbar"]["bottom"] - 1,
                                )
                                self.assertLess(deep_revealed["scrollY"], deep["scrollY"])

                                page.evaluate("window.scrollTo(0, 0)")
                                page.wait_for_timeout(100)
                                box = summary.bounding_box()
                                page.mouse.click(
                                    box["x"] + box["width"] / 2,
                                    box["y"] + box["height"] / 2,
                                )
                                expect(page.locator('#workspace-theme-mobile')).to_be_visible()
                                page.keyboard.press("Tab")
                                page.keyboard.press("Tab")
                                top_revealed = page.evaluate(STATE_JS)
                                self.assertIn(
                                    "Resume first-run setup", top_revealed["active"]["text"])
                                self.assertTrue(top_revealed["active"]["visible"])
                                self.assertGreaterEqual(
                                    top_revealed["active"]["rect"]["top"],
                                    top_revealed["topbar"]["bottom"] - 1,
                                )
                                context.close()

                        # 1440 layout: desktop appearance and navigation remain
                        # intact; the mobile utilities disclosure is hidden.
                        for reduced in (True, False):
                            context = browser.new_context(
                                color_scheme="light", viewport={"width": 1440, "height": 900},
                                reduced_motion="reduce" if reduced else "no-preference",
                            )
                            context.route(
                                "**/*",
                                lambda route: route.continue_()
                                if urlsplit(route.request.url).netloc == urlsplit(origin).netloc
                                else (external.append(route.request.url), route.abort()),
                            )
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile', 'fixture');"
                                "localStorage.setItem('mjobs-theme', 'light');"
                            )
                            page = context.new_page()
                            page.goto(origin, wait_until="domcontentloaded")
                            page.get_by_role("navigation", name="Main navigation").get_by_role(
                                "button", name="Documents", exact=True).click()
                            expect(page.get_by_role("region", name="First-run setup")).to_be_visible()
                            page.get_by_role("region", name="First-run setup").get_by_role(
                                "button", name="Set up later", exact=True).click()
                            expect(page.get_by_role(
                                "button", name="Resume first-run setup")).to_be_visible()
                            page.mouse.wheel(0, 125)
                            page.wait_for_timeout(100)
                            desktop = page.evaluate(STATE_JS)
                            self.assertEqual(desktop["topbarPosition"], "static")
                            self.assertFalse(desktop["menuVisible"])
                            self.assertEqual(desktop["scrollWidth"], 1440)
                            self.assertEqual(
                                desktop["safetyText"],
                                "Manual review only External submission OFF",
                            )
                            expect(page.locator(
                                '.desktop-appearance select#workspace-theme')).to_be_visible()
                            expect(page.locator('.mobile-utilities')).to_be_hidden()
                            page.get_by_role("navigation", name="Main navigation").get_by_role(
                                "button", name="Jobs", exact=True).click()
                            expect(page.locator("main .jobs-screen")).to_be_visible()
                            context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])
            self.assertFalse(thread.is_alive(), "Isolated sticky shell API leaked")


if __name__ == "__main__":
    unittest.main()
