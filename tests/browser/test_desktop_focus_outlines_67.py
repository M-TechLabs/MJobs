"""Desktop Settings/Profile outline clearance and 200% zoom focus coverage (item 67)."""
from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"

STATE_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const text = (el.getAttribute('aria-label') || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const r = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  const outlineWidth = parseFloat(style.outlineWidth) || 0;
  const outlineOffset = parseFloat(style.outlineOffset) || 0;
  const overhang = style.outlineStyle !== 'none' ? outlineWidth + Math.max(0, outlineOffset) : 0;
  const ring = {
    top: r.top - overhang,
    bottom: r.bottom + overhang,
    left: r.left - overhang,
    right: r.right + overhang,
  };
  const clippedBy = [];
  if (ring.top < -0.5) clippedBy.push('viewport-top:' + Math.round(-ring.top));
  if (ring.bottom > innerHeight + 0.5) clippedBy.push('viewport-bottom:' + Math.round(ring.bottom - innerHeight));
  if (ring.left < -0.5) clippedBy.push('viewport-left:' + Math.round(-ring.left));
  if (ring.right > innerWidth + 0.5) clippedBy.push('viewport-right:' + Math.round(ring.right - innerWidth));
  const header = document.querySelector('.app-topbar');
  const headerStyle = header ? getComputedStyle(header) : null;
  if (header && headerStyle && (headerStyle.position === 'sticky' || headerStyle.position === 'fixed')
      && !el.closest('.app-topbar')) {
    const headerBottom = header.getBoundingClientRect().bottom;
    if (headerBottom > 0 && ring.top < headerBottom - 0.5) {
      clippedBy.push('sticky-topbar:' + Math.round(headerBottom - ring.top));
    }
  }
  const bottom = document.querySelector('.mobile-bottom-nav');
  const bottomStyle = bottom ? getComputedStyle(bottom) : null;
  if (bottom && bottomStyle && bottomStyle.display !== 'none' && !el.closest('.mobile-bottom-nav')) {
    const bottomRect = bottom.getBoundingClientRect();
    if (bottomRect.height > 0 && ring.bottom > bottomRect.top + 0.5) {
      clippedBy.push('fixed-nav:' + Math.round(ring.bottom - bottomRect.top));
    }
  }
  let ancestor = el.parentElement;
  while (ancestor && ancestor !== document.documentElement) {
    const a = getComputedStyle(ancestor);
    if (a.overflowX !== 'visible' || a.overflowY !== 'visible') {
      const ar = ancestor.getBoundingClientRect();
      const clip = {
        left: ar.left + (parseFloat(a.borderLeftWidth) || 0),
        top: ar.top + (parseFloat(a.borderTopWidth) || 0),
        right: ar.right - (parseFloat(a.borderRightWidth) || 0),
        bottom: ar.bottom - (parseFloat(a.borderBottomWidth) || 0),
      };
      const name = (typeof ancestor.className === 'string' && ancestor.className) || ancestor.tagName;
      if (a.overflowY !== 'visible' && ring.top < clip.top) clippedBy.push('ancestor-top:' + name + ':' + Math.round(clip.top - ring.top));
      if (a.overflowY !== 'visible' && ring.bottom > clip.bottom) clippedBy.push('ancestor-bottom:' + name + ':' + Math.round(ring.bottom - clip.bottom));
      if (a.overflowX !== 'visible' && ring.left < clip.left) clippedBy.push('ancestor-left:' + name + ':' + Math.round(clip.left - ring.left));
      if (a.overflowX !== 'visible' && ring.right > clip.right) clippedBy.push('ancestor-right:' + name + ':' + Math.round(ring.right - clip.right));
    }
    ancestor = ancestor.parentElement;
  }
  return {
    tag: el.tagName,
    text: text.slice(0, 100),
    className: typeof el.className === 'string' ? el.className : '',
    inShell: !!el.closest('.sidebar, .app-topbar, .mobile-bottom-nav, .skip-link, dialog, .more-sheet'),
    inRail: !!el.closest('.profile-management-rail-inner'),
    rect: { top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height },
    ring,
    clippedBy,
    outlineStyle: style.outlineStyle,
    outlineWidth,
    outlineOffset,
    outlineColor: style.outlineColor,
    hitsSelf: (() => {
      const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      return !!hit && (hit === el || el.contains(hit));
    })(),
    scrollY,
    innerWidth,
    innerHeight,
    overflowX: document.documentElement.scrollWidth - innerWidth,
  };
}"""


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class DesktopFocusOutlines67BrowserTests(unittest.TestCase):
    def _serve(self, root):
        store = Store(f"sqlite:///{(root / 'focus-desktop.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(store, origin, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        return store, sock, origin, server, thread

    def _open(self, browser, origin, route, width, height, theme):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            reduced_motion="reduce",
            service_workers="block",
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', 'fixture');"
            "localStorage.setItem('mjobs-theme', %r);"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture', '1');" % theme
        )
        external, writes, page_errors = [], [], []

        def local_only(route_object):
            parsed = urlsplit(route_object.request.url)
            if parsed.netloc != urlsplit(origin).netloc:
                external.append(route_object.request.url)
                route_object.abort()
                return
            if route_object.request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((route_object.request.method, parsed.path))
            route_object.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(15000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(origin, wait_until="domcontentloaded")
        navigate_to_tab(page, "Settings" if route == "settings" else "Profile")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(350)
        if route == "settings":
            page.wait_for_selector(".ai-task-settings fieldset")
        else:
            page.wait_for_selector(".profile-ledger .profile-section-nav")
        page.evaluate("window.scrollTo(0, 0)")
        page.locator(".skip-link").focus()
        return context, page, external, writes, page_errors

    def _assert_outline_clear(self, state, label):
        self.assertIsNotNone(state, label)
        self.assertFalse(state["inShell"], f"{label}: unexpected shell focus: {state}")
        self.assertEqual(state["outlineStyle"], "solid", f"{label}: outline style: {state}")
        self.assertGreaterEqual(state["outlineWidth"], 3, f"{label}: outline width: {state}")
        self.assertNotEqual(state["outlineColor"], "rgba(0, 0, 0, 0)", label)
        self.assertEqual(state["clippedBy"], [], f"{label}: outline clipped: {state}")
        self.assertLessEqual(state["overflowX"], 0.5, f"{label}: horizontal overflow: {state}")
        self.assertTrue(state["hitsSelf"], f"{label}: center hit: {state}")

    def _tab_to_settings_targets(self, page, label):
        seen = {}
        for _ in range(80):
            page.keyboard.press("Tab")
            page.wait_for_timeout(25)
            state = page.evaluate(STATE_JS)
            if not state or state["inShell"]:
                continue
            text = state["text"]
            if text in {"Free-form answers provider", "Preview AI work plan", "Save AI cost policy"}:
                self._assert_outline_clear(state, f"{label} forward {text}")
                seen[text] = state
            if text == "Save AI cost policy":
                break
        for required in ("Free-form answers provider", "Preview AI work plan", "Save AI cost policy"):
            self.assertIn(required, seen, f"{label}: forward did not focus {required}")
        reverse_seen = set()
        for _ in range(80):
            page.keyboard.press("Shift+Tab")
            page.wait_for_timeout(25)
            state = page.evaluate(STATE_JS)
            if not state or state["inShell"]:
                continue
            if state["text"] in {"Free-form answers provider", "Cover letters provider", "Resume tailoring provider"}:
                self._assert_outline_clear(state, f"{label} reverse {state['text']}")
                reverse_seen.add(state["text"])
            if state["text"] == "Resume tailoring provider":
                break
        self.assertIn("Resume tailoring provider", reverse_seen, f"{label}: reverse did not focus Resume tailoring provider")

    def _profile_rail_forward_backward(self, page, label):
        state = None
        for _ in range(80):
            page.keyboard.press("Tab")
            page.wait_for_timeout(20)
            candidate = page.evaluate(STATE_JS)
            if candidate and candidate["text"] == "Save profile" and candidate["inRail"]:
                state = candidate
                break
        self.assertIsNotNone(state, f"{label}: could not focus rail Save profile")
        self._assert_outline_clear(state, f"{label} forward Save profile")
        self.assertTrue(state["inRail"], f"{label}: Save profile not in rail: {state}")
        for expected_label in ["Career facts", "Answers", "Resumes", "Contact", "Preferences", "Data & backup"]:
            page.keyboard.press("Tab")
            page.wait_for_timeout(25)
            state = page.evaluate(STATE_JS)
            self._assert_outline_clear(state, f"{label} forward {expected_label}")
            self.assertEqual(state["text"], expected_label, f"{label}: got {state['text']} for {expected_label}")
            self.assertTrue(state["inRail"], f"{label}: {expected_label} not in rail: {state}")
        backward = []
        for expected_label in ["Preferences", "Contact", "Resumes", "Answers", "Career facts", "Save profile"]:
            page.keyboard.press("Shift+Tab")
            page.wait_for_timeout(25)
            state = page.evaluate(STATE_JS)
            self._assert_outline_clear(state, f"{label} backward {expected_label}")
            self.assertEqual(state["text"], expected_label, f"{label}: reverse got {state['text']}")
            self.assertTrue(state["inRail"], f"{label}: reverse {expected_label} not in rail: {state}")
            backward.append(expected_label)
        self.assertEqual(backward, ["Preferences", "Contact", "Resumes", "Answers", "Career facts", "Save profile"])

    def test_desktop_settings_and_profile_focus_outlines_light_dark_and_200_percent_zoom(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-desktop-focus-outlines-67-") as directory:
            root = Path(directory)
            store, sock, origin, server, thread = self._serve(root)
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated desktop focus API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for theme in ("light", "dark"):
                            for width, height, mode in (
                                (320, 800, "mobile"),
                                (390, 844, "mobile"),
                                (1440, 900, "desktop"),
                                (720, 450, "200%-zoom"),
                            ):
                                label = f"settings-{mode}-{width}x{height}-{theme}"
                                context, page, external, writes, page_errors = self._open(
                                    browser, origin, "settings", width, height, theme,
                                )
                                try:
                                    self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
                                    self._tab_to_settings_targets(page, label)
                                    self.assertEqual(page.evaluate(
                                        "document.documentElement.scrollWidth - window.innerWidth"), 0)
                                    self.assertEqual(page_errors, [])
                                    self.assertEqual(external, [])
                                    self.assertEqual(writes, [])
                                finally:
                                    context.close()

                            label = f"profile-rail-1440x900-{theme}"
                            context, page, external, writes, page_errors = self._open(
                                browser, origin, "profile", 1440, 900, theme,
                            )
                            try:
                                self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
                                self._profile_rail_forward_backward(page, label)
                                # Keep the desktop sticky rail and pointer activation intact.
                                page.evaluate("window.scrollTo(0, 1400)")
                                page.wait_for_timeout(200)
                                rail_top = page.locator(".profile-management-rail-inner").bounding_box()["y"]
                                self.assertGreaterEqual(rail_top, 0)
                                self.assertLessEqual(rail_top, 40)
                                contact = page.locator(".profile-section-nav button", has_text="Contact")
                                box = contact.bounding_box()
                                self.assertIsNotNone(box)
                                hit = page.evaluate(
                                    """({x, y}) => {
                                      const hit = document.elementFromPoint(x, y);
                                      return hit ? hit.closest('button')?.textContent?.trim() || hit.tagName : null;
                                    }""",
                                    {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2},
                                )
                                self.assertEqual(hit, "Contact", f"{label}: rail pointer hit: {hit}")
                                self.assertEqual(page_errors, [])
                                self.assertEqual(external, [])
                                self.assertEqual(writes, [])
                            finally:
                                context.close()

                            label = f"profile-200%-zoom-{theme}"
                            context, page, external, writes, page_errors = self._open(
                                browser, origin, "profile", 720, 450, theme,
                            )
                            try:
                                self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
                                self._profile_rail_forward_backward(page, label)
                                self.assertEqual(page.evaluate(
                                    "document.documentElement.scrollWidth - window.innerWidth"), 0)
                                self.assertEqual(page_errors, [])
                                self.assertEqual(external, [])
                                self.assertEqual(writes, [])
                            finally:
                                context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
