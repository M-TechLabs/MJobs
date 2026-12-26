"""Short-height mobile shell layout and keyboard focus coverage (item 67)."""
from copy import deepcopy
from pathlib import Path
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
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


ROOT = Path(__file__).resolve().parents[2]

METRICS_JS = """() => {
  const rect = sel => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return {top:r.top, bottom:r.bottom, left:r.left, right:r.right, width:r.width, height:r.height,
            display:s.display, visibility:s.visibility, position:s.position};
  };
  const header = rect('.app-topbar');
  const nav = rect('.mobile-bottom-nav');
  const safety = document.querySelector('.persistent-safety');
  const setupResume = [...document.querySelectorAll('main button')]
    .find(button => /Resume first-run setup|Continue setup/.test(button.textContent || ''));
  const setupRect = setupResume ? (() => {
    const r = setupResume.getBoundingClientRect();
    const s = getComputedStyle(setupResume);
    return {top:r.top, bottom:r.bottom, height:r.height, display:s.display, visibility:s.visibility,
            text:(setupResume.textContent || '').replace(/\\s+/g, ' ').trim()};
  })() : null;
  const navButtons = [...document.querySelectorAll('.mobile-bottom-nav button')].map(button => {
    const r = button.getBoundingClientRect();
    return {label:button.getAttribute('aria-label') || (button.textContent || '').trim(),
            text:(button.textContent || '').replace(/\\s+/g, ' ').trim(),
            width:r.width, height:r.height, visible:r.width > 0 && r.height > 0};
  });
  const actions = {
    profileSelect: rect('#active-profile'),
    newProfile: (() => {
      const button = [...document.querySelectorAll('.app-topbar button')]
        .find(candidate => candidate.textContent.trim() === 'New profile');
      if (!button) return null;
      const r = button.getBoundingClientRect();
      return {top:r.top, bottom:r.bottom, left:r.left, right:r.right, width:r.width, height:r.height};
    })(),
    language: rect('.app-topbar .documents-language-control select'),
    mobileUtilities: rect('.app-topbar .mobile-utilities summary'),
    desktopAppearance: rect('.app-topbar .desktop-appearance select'),
  };
  const contentHeading = document.querySelector('main#main-content h1, main#main-content h2');
  return {
    viewport: {width:innerWidth, height:innerHeight, dpr:devicePixelRatio},
    scrollY, scrollHeight:document.documentElement.scrollHeight,
    overflowX:document.documentElement.scrollWidth - innerWidth,
    header, nav,
    clearBand: header && nav ? nav.top - header.bottom : null,
    safety: safety ? {
      text:(safety.textContent || '').replace(/\\s+/g, ' ').trim(),
      visible:safety.getBoundingClientRect().height > 0,
      containsBoth:/Manual review only/.test(safety.textContent || '') && /External submission OFF/.test(safety.textContent || ''),
    } : null,
    setup: setupRect,
    navButtons, actions,
    content: contentHeading ? (() => {
      const r = contentHeading.getBoundingClientRect();
      return {tag:contentHeading.tagName, text:(contentHeading.textContent || '').trim().slice(0,80),
              height:r.height, display:getComputedStyle(contentHeading).display};
    })() : null,
    rootScrollPaddingTop:getComputedStyle(document.documentElement).scrollPaddingTop,
    rootScrollPaddingBottom:getComputedStyle(document.documentElement).scrollPaddingBottom,
  };
}"""

FOCUS_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  const text = (el.getAttribute('aria-label') || el.textContent || '').replace(/\\s+/g, ' ').trim();
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  const width = parseFloat(s.outlineWidth) || 0;
  const offset = parseFloat(s.outlineOffset) || 0;
  const over = s.outlineStyle !== 'none' ? width + Math.max(0, offset) : 0;
  const ring = {top:r.top - over, bottom:r.bottom + over, left:r.left - over, right:r.right + over};
  const header = document.querySelector('.app-topbar')?.getBoundingClientRect();
  const navEl = document.querySelector('.mobile-bottom-nav');
  const navRect = navEl ? navEl.getBoundingClientRect() : null;
  const navVisible = !!navRect && navRect.height > 0 && getComputedStyle(navEl).display !== 'none';
  const inHeader = !!el.closest('.app-topbar');
  const inNav = !!el.closest('.mobile-bottom-nav');
  const nav = document.createElement('div');
  const clippedBy = [];
  if (ring.top < -0.5) clippedBy.push('viewport-top:' + Math.round(-ring.top));
  if (ring.bottom > innerHeight + 0.5) clippedBy.push('viewport-bottom:' + Math.round(ring.bottom - innerHeight));
  if (ring.left < -0.5) clippedBy.push('viewport-left:' + Math.round(-ring.left));
  if (ring.right > innerWidth + 0.5) clippedBy.push('viewport-right:' + Math.round(ring.right - innerWidth));
  if (header && !inHeader && header.bottom > 0 && ring.top < header.bottom - 0.5) {
    clippedBy.push('sticky-topbar:' + Math.round(header.bottom - ring.top));
  }
  if (navVisible && !inNav && ring.bottom > navRect.top + 0.5) {
    clippedBy.push('fixed-nav:' + Math.round(ring.bottom - navRect.top));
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
      if (a.overflowY !== 'visible' && ring.bottom > clip.bottom) clippedBy.push('ancestor-bottom:' + name + ':' + Math.round(clip.bottom - ring.bottom));
      if (a.overflowX !== 'visible' && ring.left < clip.left) clippedBy.push('ancestor-left:' + name + ':' + Math.round(clip.left - ring.left));
      if (a.overflowX !== 'visible' && ring.right > clip.right) clippedBy.push('ancestor-right:' + name + ':' + Math.round(ring.right - clip.right));
    }
    ancestor = ancestor.parentElement;
  }
  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return {
    tag:el.tagName,
    text:text.slice(0,100),
    isSkip:!!el.closest('.skip-link'),
    inHeader, inNav, inMain:!!el.closest('main#main-content') && !inHeader,
    inProfileNav:!!el.closest('.profile-section-nav'),
    rect:{top:r.top, bottom:r.bottom, left:r.left, right:r.right, width:r.width, height:r.height},
    ring,
    clippedBy,
    outlineStyle:s.outlineStyle,
    outlineWidth:width,
    outlineOffset:offset,
    hitsSelf:!!hit && (hit === el || el.contains(hit)),
    headerBottom:header ? header.bottom : null,
    navTop:navVisible ? navRect.top : null,
    scrollY,
    overflowX:document.documentElement.scrollWidth - innerWidth,
  };
}"""

METRIC_CASES = [
    ("Profile", "profile", 640, 360, 1, "light"),
    ("Profile", "profile", 640, 360, 1, "dark"),
    ("Profile", "profile", 640, 360, 2, "light"),
    ("Profile", "profile", 720, 450, 1, "light"),
    ("Profile", "profile", 720, 450, 1, "dark"),
    ("Profile", "profile", 320, 800, 1, "light"),
    ("Profile", "profile", 320, 800, 1, "dark"),
    ("Profile", "profile", 390, 844, 1, "light"),
    ("Profile", "profile", 390, 844, 1, "dark"),
    ("Profile", "profile", 1440, 900, 1, "light"),
    ("Profile", "profile", 1440, 900, 1, "dark"),
    ("Dashboard", "dashboard", 640, 360, 1, "light"),
    ("Dashboard", "dashboard", 640, 360, 1, "dark"),
]

FOCUS_CASES = [
    ("Profile", 640, 360, 1, "light"),
    ("Profile", 640, 360, 1, "dark"),
    ("Profile", 640, 360, 2, "light"),
    ("Profile", 720, 450, 1, "light"),
    ("Profile", 720, 450, 1, "dark"),
]


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class ShortHeightShell67BrowserTests(unittest.TestCase):
    def _start(self, root):
        store = Store(f"sqlite:///{(root / 'short-height.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile(deepcopy(PROFILE))
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(store, origin, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                self.fail("Isolated short-height shell API did not start")
            time.sleep(0.02)
        return store, sock, origin, server, thread

    def _stop(self, store, sock, server, thread):
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        store.engine.dispose()

    def _context(self, browser, origin, width, height, dpr, theme):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=dpr,
            reduced_motion="reduce",
            service_workers="block",
            color_scheme=theme,
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', 'fixture');"
            "localStorage.setItem('mjobs-theme', %r);"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture', '1');" % theme
        )
        external, writes, page_errors = [], [], []

        def local_only(route):
            parsed = urlsplit(route.request.url)
            if parsed.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
                return
            if route.request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((route.request.method, parsed.path))
            route.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(15000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        return context, page, external, writes, page_errors

    def _open(self, browser, origin, tab, width, height, dpr, theme):
        context, page, external, writes, page_errors = self._context(browser, origin, width, height, dpr, theme)
        page.goto(origin, wait_until="domcontentloaded")
        navigate_to_tab(page, tab)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(350)
        if tab == "Profile":
            page.wait_for_selector(".profile-ledger .profile-section-nav")
        page.evaluate("window.scrollTo(0, 0)")
        return context, page, external, writes, page_errors

    def _assert_focus_stop(self, state, label):
        self.assertFalse(state["isSkip"], f"{label}: unexpected skip-link stop")
        self.assertEqual(state["outlineStyle"], "solid", f"{label}: focus outline style {state}")
        self.assertGreaterEqual(state["outlineWidth"], 3, f"{label}: focus outline width {state}")
        self.assertEqual(state["clippedBy"], [], f"{label}: focus ring clipped {state}")
        self.assertTrue(state["hitsSelf"], f"{label}: hit test {state}")
        self.assertLessEqual(state["overflowX"], 0.5, f"{label}: horizontal overflow {state}")

    def _walk_focus(self, page, direction, label):
        seen = []
        first_key = None
        for step in range(280):
            page.keyboard.press("Tab" if direction == "forward" else "Shift+Tab")
            page.wait_for_timeout(12)
            state = page.evaluate(FOCUS_JS)
            if state is None:
                if seen:
                    break
                continue
            if state["isSkip"]:
                if step > 10:
                    break
                continue
            key = (state["tag"], state["text"], round(state["rect"]["left"], 1), round(state["rect"]["top"], 1))
            if first_key is None:
                first_key = key
            elif key == first_key and len(seen) > 20:
                break
            self._assert_focus_stop(state, f"{label} {direction} step {step+1}")
            if state["inMain"] and state["text"] != "Contact":
                self.assertIsNotNone(state["headerBottom"], f"{label}: missing header")
            seen.append(state)
        self.assertGreater(len(seen), 25, f"{label}: unexpectedly short {direction} traversal")
        return seen

    def test_short_height_shell_metrics_safety_navigation_setup_and_baseline(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-short-height-metrics-67-") as directory:
            root = Path(directory)
            store, sock, origin, server, thread = self._start(root)
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for tab, route, width, height, dpr, theme in METRIC_CASES:
                            label = f"{route}-{width}x{height}-dpr{dpr}-{theme}"
                            context, page, external, writes, page_errors = self._open(
                                browser, origin, tab, width, height, dpr, theme,
                            )
                            try:
                                self.assertEqual(page.evaluate("document.documentElement.dataset.theme"), theme)
                                state = page.evaluate(METRICS_JS)
                                self.assertLessEqual(state["overflowX"], 0.5, f"{label}: overflow {state}")
                                self.assertGreater(state["scrollHeight"], state["viewport"]["height"], label)
                                safety = state["safety"]
                                self.assertIsNotNone(safety, label)
                                self.assertTrue(safety["visible"], f"{label}: safety hidden")
                                self.assertTrue(safety["containsBoth"], f"{label}: safety wording missing: {safety}")
                                self.assertIsNotNone(state["setup"], f"{label}: setup action missing")
                                self.assertGreater(state["setup"]["height"], 0, f"{label}: setup hidden")
                                self.assertNotEqual(state["setup"]["display"], "none", label)
                                self.assertIn("Resume first-run setup", state["setup"]["text"] + " Continue setup", label)
                                self.assertIsNotNone(state["content"], f"{label}: content missing")
                                self.assertGreater(state["content"]["height"], 0, label)
                                self.assertNotEqual(state["content"]["display"], "none", label)
                                actions = state["actions"]
                                self.assertIsNotNone(actions["profileSelect"], label)
                                self.assertGreater(actions["profileSelect"]["height"], 0, label)
                                self.assertGreater(actions["newProfile"]["height"], 0, label)
                                self.assertGreater(actions["language"]["height"], 0, label)
                                header = state["header"]
                                self.assertIsNotNone(header, label)
                                if width <= 780:
                                    self.assertEqual(header["position"], "sticky", label)
                                    self.assertIsNotNone(actions["mobileUtilities"], label)
                                    self.assertGreaterEqual(actions["mobileUtilities"]["width"], 44, label)
                                    self.assertGreaterEqual(actions["mobileUtilities"]["height"], 44, label)
                                    nav = state["nav"]
                                    self.assertIsNotNone(nav, label)
                                    self.assertEqual(nav["position"], "fixed", label)
                                    self.assertEqual(len(state["navButtons"]), 5, label)
                                    self.assertTrue(all(button["visible"] for button in state["navButtons"]), label)
                                    self.assertTrue(all(button["height"] >= 44 for button in state["navButtons"]), label)
                                    labels = [button["label"] for button in state["navButtons"]]
                                    for expected in ("Dashboard", "Jobs", "Applications", "Review Queue"):
                                        self.assertIn(expected, labels, f"{label}: nav label {expected}")
                                    self.assertTrue(any("More" in value for value in labels), f"{label}: More nav {labels}")
                                    if height <= 480:
                                        self.assertGreaterEqual(header["height"], 120, label)
                                        self.assertLessEqual(header["height"], 185, label)
                                        self.assertLessEqual(nav["height"], 56, label)
                                        self.assertGreaterEqual(nav["height"], 44, label)
                                        if width == 640:
                                            self.assertGreaterEqual(state["clearBand"], 130, label)
                                        if width == 720:
                                            self.assertGreaterEqual(state["clearBand"], 220, label)
                                        self.assertGreaterEqual(state["setup"]["top"], header["bottom"] - 0.5, label)
                                        self.assertLessEqual(state["setup"]["bottom"], nav["top"] + 0.5, label)
                                    else:
                                        # Common phone portrait remains on the existing mobile chrome.
                                        if width == 390:
                                            self.assertGreaterEqual(header["height"], 240, label)
                                        if width == 320:
                                            self.assertGreaterEqual(header["height"], 270, label)
                                    # Sticky header stays pinned after scrolling.
                                    page.evaluate("window.scrollTo(0, 220)")
                                    page.wait_for_timeout(100)
                                    pinned = page.evaluate(METRICS_JS)["header"]["top"]
                                    self.assertAlmostEqual(pinned, 0, delta=0.5, msg=label)
                                    page.evaluate("window.scrollTo(0, 0)")
                                else:
                                    self.assertIsNotNone(actions["desktopAppearance"], label)
                                    self.assertIsNone(state["nav"], label)
                                    self.assertLessEqual(header["height"], 140, label)
                                # Navigation More sheet remains operational on short-height mobile.
                                if route == "profile" and width == 640 and height == 360 and dpr == 1 and theme == "light":
                                    more = page.locator(".mobile-bottom-nav button[aria-expanded]")
                                    more.click()
                                    dialog = page.get_by_role("dialog")
                                    expect(dialog).to_be_visible()
                                    self.assertGreater(dialog.locator(".more-sheet-item").count(), 10)
                                    page.keyboard.press("Escape")
                                    expect(dialog).not_to_be_visible()
                                    expect(more).to_be_focused()
                                # Appearance disclosure opens without hiding safety and closes on Escape.
                                if route == "profile" and width == 640 and height == 360 and dpr == 1 and theme == "light":
                                    utilities = page.locator(".mobile-utilities summary")
                                    utilities.click()
                                    menu = page.locator(".mobile-utilities-menu")
                                    expect(menu).to_be_visible()
                                    self.assertTrue(page.locator(".persistent-safety").is_visible())
                                    self.assertIn("Appearance", menu.inner_text())
                                    self.assertIn("Local services", menu.inner_text())
                                    page.keyboard.press("Escape")
                                    expect(menu).not_to_be_visible()
                                    expect(utilities).to_be_focused()
                                self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0, label)
                                self.assertEqual(page_errors, [], label)
                                self.assertEqual(external, [], label)
                                self.assertEqual(writes, [], label)
                            finally:
                                context.close()
                    finally:
                        browser.close()
            finally:
                self._stop(store, sock, server, thread)

    def test_short_height_every_keyboard_stop_and_contact_both_directions(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-short-height-focus-67-") as directory:
            root = Path(directory)
            store, sock, origin, server, thread = self._start(root)
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for tab, width, height, dpr, theme in FOCUS_CASES:
                            label = f"profile-{width}x{height}-dpr{dpr}-{theme}"
                            context, page, external, writes, page_errors = self._open(
                                browser, origin, tab, width, height, dpr, theme,
                            )
                            try:
                                page.locator(".skip-link").focus()
                                forward = self._walk_focus(page, "forward", label)
                                forward_contact = [state for state in forward if state["inProfileNav"] and state["text"] == "Contact"]
                                self.assertGreaterEqual(len(forward_contact), 1, f"{label}: Contact not reached forward")
                                for state in forward_contact:
                                    self.assertGreaterEqual(state["ring"]["top"], state["headerBottom"] - 0.5, f"{label}: forward Contact under header {state}")
                                    self.assertLessEqual(state["ring"]["bottom"], state["navTop"] + 0.5, f"{label}: forward Contact under nav {state}")
                                self.assertGreater(len([state for state in forward if state["inProfileNav"]]), 5, label)
                                reverse = self._walk_focus(page, "reverse", label)
                                reverse_contact = [state for state in reverse if state["inProfileNav"] and state["text"] == "Contact"]
                                self.assertGreaterEqual(len(reverse_contact), 1, f"{label}: Contact not reached reverse")
                                for state in reverse_contact:
                                    self.assertGreaterEqual(state["ring"]["top"], state["headerBottom"] - 0.5, f"{label}: reverse Contact under header {state}")
                                    self.assertLessEqual(state["ring"]["bottom"], state["navTop"] + 0.5, f"{label}: reverse Contact under nav {state}")
                                self.assertEqual(
                                    [state["text"] for state in forward if state["inHeader"]],
                                    [state["text"] for state in reverse if state["inHeader"]][::-1],
                                    f"{label}: header order mismatch",
                                )
                                self.assertEqual(
                                    [state["text"] for state in forward if state["inNav"]],
                                    [state["text"] for state in reverse if state["inNav"]][::-1],
                                    f"{label}: nav order mismatch",
                                )
                                # Pointer Contact remains hittable once scrolled into the usable band.
                                contact = page.locator(".profile-section-nav button", has_text="Contact")
                                contact.scroll_into_view_if_needed()
                                box = contact.bounding_box()
                                self.assertIsNotNone(box, label)
                                hit = page.evaluate(
                                    """({x, y}) => {
                                      const hit = document.elementFromPoint(x, y);
                                      return hit ? (hit.closest('button')?.textContent || hit.tagName).trim() : null;
                                    }""",
                                    {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2},
                                )
                                self.assertEqual(hit, "Contact", f"{label}: Contact pointer hit {hit}")
                                contact.click()
                                expect(contact).to_have_attribute("aria-current", "location")
                                self.assertEqual(page.evaluate("document.documentElement.scrollWidth - innerWidth"), 0)
                                self.assertEqual(page_errors, [], label)
                                self.assertEqual(external, [], label)
                                self.assertEqual(writes, [], label)
                            finally:
                                context.close()
                    finally:
                        browser.close()
            finally:
                self._stop(store, sock, server, thread)


if __name__ == "__main__":
    unittest.main()
