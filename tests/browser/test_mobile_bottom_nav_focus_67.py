"""Focused mobile bottom-navigation focus-ring check for UI/UX item 67.

Runs headless Chromium against built apps/web/dist with an isolated temporary
fictional SQLite fixture and loopback-only FastAPI server. Covers the seven
core routes at 320x800 and 390x844 in light and dark themes plus short-height
mobile shell sizes: every bottom-navigation button keeps its 44px touch area,
3px solid token focus ring and existing keyboard order, and the ring is never
clipped by the viewport or fixed navigation edges. No external request, write
or persistent process is started.

It also documents the reported mobile DOM-order observation (fixed bottom
navigation before main content): the raw Tab order from the skip link still
visits the five bottom-navigation buttons first, but the existing skip link is
visible when keyboard-focused, moves focus to main#main-content on Enter and
keeps the next Tab inside main. That is a landmark/visual-order caveat, not a
keyboard bypass defect; the DOM is intentionally left unchanged.
"""
from __future__ import annotations

import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence.store import Store
from tests.browser.test_pipeline_layout_67 import _seed


ROOT = Path(__file__).resolve().parents[2]
CORE_ROUTES = (
    ("Dashboard", "dashboard"),
    ("Jobs", "jobs"),
    ("Applications", "applications"),
    ("Settings", "settings"),
    ("Documents", "documents"),
    ("Sources", "sources"),
    ("Review Queue", "review-queue"),
)
VIEWPORTS = ((320, 800), (390, 844))
THEMES = ("light", "dark")
SHORT_HEIGHT_CASES = (
    (640, 360, "light"),
    (640, 360, "dark"),
    (720, 450, "light"),
    (720, 450, "dark"),
)

STATE_JS = r"""() => {
  const el = document.activeElement;
  const nav = document.querySelector('.mobile-bottom-nav');
  const navRect = nav ? nav.getBoundingClientRect() : null;
  const navStyle = nav ? getComputedStyle(nav) : null;
  const header = document.querySelector('.app-topbar');
  const headerRect = header ? header.getBoundingClientRect() : null;
  const headerStyle = header ? getComputedStyle(header) : null;
  const describeButton = (node) => {
    if (!node) return null;
    const r = node.getBoundingClientRect();
    const s = getComputedStyle(node);
    const width = parseFloat(s.outlineWidth) || 0;
    const offset = parseFloat(s.outlineOffset) || 0;
    const style = s.outlineStyle;
    // Outline outer edge sits offset + width from the border edge. A negative
    // offset moves it inside the control, so only positive outer reach is used.
    const overhang = style !== 'none' ? Math.max(0, offset + width) : 0;
    const ring = {
      left: r.left - overhang,
      right: r.right + overhang,
      top: r.top - overhang,
      bottom: r.bottom + overhang,
    };
    const clippedBy = [];
    if (ring.left < -0.5) clippedBy.push('viewport-left:' + (-ring.left).toFixed(2));
    if (ring.right > innerWidth + 0.5) clippedBy.push('viewport-right:' + (ring.right - innerWidth).toFixed(2));
    if (ring.top < -0.5) clippedBy.push('viewport-top:' + (-ring.top).toFixed(2));
    if (ring.bottom > innerHeight + 0.5) clippedBy.push('viewport-bottom:' + (ring.bottom - innerHeight).toFixed(2));
    if (navRect && nav.contains(node)) {
      if (ring.left < navRect.left - 0.5) clippedBy.push('nav-left:' + (navRect.left - ring.left).toFixed(2));
      if (ring.right > navRect.right + 0.5) clippedBy.push('nav-right:' + (ring.right - navRect.right).toFixed(2));
      if (ring.top < navRect.top - 0.5) clippedBy.push('nav-top:' + (navRect.top - ring.top).toFixed(2));
      if (ring.bottom > navRect.bottom + 0.5) clippedBy.push('nav-bottom:' + (ring.bottom - navRect.bottom).toFixed(2));
    }
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return {
      tag: node.tagName,
      label: node.getAttribute('aria-label') || (node.textContent || '').replace(/\s+/g, ' ').trim(),
      destination: node.getAttribute('data-navigation-destination'),
      navLabel: (node.querySelector('.nav-label')?.textContent || '').trim(),
      hasExpanded: node.hasAttribute('aria-expanded'),
      rect: {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height},
      ring,
      clippedBy,
      outlineStyle: style,
      outlineWidth: width,
      outlineOffset: offset,
      outlineColor: s.outlineColor,
      focusVisible: node.matches(':focus-visible'),
      hitsSelf: !!hit && (hit === node || node.contains(hit)),
      inNav: !!node.closest('.mobile-bottom-nav'),
      inMain: !!node.closest('main#main-content'),
    };
  };
  return {
    active: describeButton(el),
    activeId: el ? el.id : null,
    activeTag: el ? el.tagName : null,
    innerWidth,
    innerHeight,
    overflowX: document.documentElement.scrollWidth - innerWidth,
    theme: document.documentElement.dataset.theme,
    nav: nav ? {
      rect: {left: navRect.left, right: navRect.right, top: navRect.top, bottom: navRect.bottom, width: navRect.width, height: navRect.height},
      position: navStyle.position,
      padding: navStyle.padding,
      backgroundColor: navStyle.backgroundColor,
      display: navStyle.display,
    } : null,
    header: header ? {
      rect: {left: headerRect.left, right: headerRect.right, top: headerRect.top, bottom: headerRect.bottom, width: headerRect.width, height: headerRect.height},
      position: headerStyle.position,
    } : null,
    buttons: [...document.querySelectorAll('.mobile-bottom-nav button')].map(describeButton),
    rootScrollPaddingTop: getComputedStyle(document.documentElement).scrollPaddingTop,
    rootScrollPaddingBottom: getComputedStyle(document.documentElement).scrollPaddingBottom,
  };
}"""


def _parse_rgb(value: str) -> tuple[int, int, int]:
    match = re.match(r"rgba?\(\s*(\d+)[,\s]+(\d+)[,\s]+(\d+)", value)
    if not match:
        raise AssertionError(f"Unparseable colour: {value}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _luminance(rgb: tuple[int, int, int]) -> float:
    channels = []
    for value in rgb:
        channel = value / 255
        channels.append(channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(first: tuple[int, int, int], second: tuple[int, int, int]) -> float:
    high, low = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class MobileBottomNavFocus67BrowserTests(unittest.TestCase):
    def _start(self, root: Path):
        store = Store(f"sqlite:///{(root / 'bottom-nav-focus.db').as_posix()}")
        _seed(store)
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(store, origin, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(
            target=run_owned_browser_server,
            kwargs={"server": server, "sockets": [sock]},
            daemon=True,
        )
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                self.fail("Isolated bottom-navigation focus API did not start")
            time.sleep(0.02)
        return store, sock, origin, server, thread

    def _stop(self, store, sock, server, thread):
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        store.engine.dispose()
        self.assertFalse(thread.is_alive(), "Isolated bottom-navigation focus API leaked")

    def _open(self, browser, origin, width, height, theme):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            reduced_motion="reduce",
            service_workers="block",
            locale="en-US",
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile','fixture');"
            f"localStorage.setItem('mjobs-theme','{theme}');"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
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
        page.goto(origin, wait_until="domcontentloaded")
        page.wait_for_function("() => document.querySelector('#active-profile')?.value === 'fixture'")
        page.wait_for_timeout(350)
        return context, page, external, writes, page_errors

    def _navigate(self, page, tab):
        if tab in ("Dashboard", "Jobs", "Applications", "Review Queue"):
            page.locator(
                f'nav.mobile-bottom-nav button[data-navigation-destination="{tab}"]'
            ).click()
        else:
            more = page.locator("nav.mobile-bottom-nav button[aria-expanded]")
            if more.get_attribute("aria-expanded") != "true":
                more.click()
            page.get_by_role("dialog", name="More pages").locator(
                f'button.more-sheet-item:has(strong:text-is("{tab}"))'
            ).click()
        if tab != "Dashboard":
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(350)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(100)

    def _assert_nav_focus_stop(self, state, label, width, theme):
        active = state["active"]
        self.assertIsNotNone(active, label)
        self.assertTrue(active["inNav"], f"{label}: unexpected focus target {active}")
        self.assertTrue(active["focusVisible"], f"{label}: not focus-visible {active}")
        self.assertEqual(active["outlineStyle"], "solid", label)
        self.assertEqual(active["outlineWidth"], 3, label)
        self.assertEqual(active["outlineOffset"], -3, f"{label}: {active}")
        self.assertNotEqual(active["outlineColor"], "rgba(0, 0, 0, 0)", label)
        contrast = _contrast(
            _parse_rgb(active["outlineColor"]),
            _parse_rgb(state["nav"]["backgroundColor"]),
        )
        self.assertGreaterEqual(contrast, 3.0, f"{label}: focus contrast {contrast}")
        self.assertEqual(active["clippedBy"], [], f"{label}: clipped focus ring {active}")
        self.assertGreaterEqual(active["ring"]["left"], active["rect"]["left"] - 0.5, label)
        self.assertLessEqual(active["ring"]["right"], active["rect"]["right"] + 0.5, label)
        self.assertGreaterEqual(active["ring"]["top"], active["rect"]["top"] - 0.5, label)
        self.assertLessEqual(active["ring"]["bottom"], active["rect"]["bottom"] + 0.5, label)
        self.assertGreaterEqual(active["rect"]["width"], 44, f"{label}: narrowed hit area {active}")
        self.assertGreaterEqual(active["rect"]["height"], 44, f"{label}: short hit area {active}")
        self.assertTrue(active["hitsSelf"], f"{label}: center hit failed {active}")
        self.assertGreaterEqual(active["rect"]["left"], -0.5, label)
        self.assertLessEqual(active["rect"]["right"], width + 0.5, label)
        self.assertLessEqual(state["overflowX"], 0.5, label)
        self.assertEqual(state["theme"], theme, label)

    def _assert_nav_buttons(self, state, label, width):
        buttons = state["buttons"]
        self.assertEqual(len(buttons), 5, label)
        for index, button in enumerate(buttons):
            item_label = f"{label} button {index + 1} {button['label']}"
            self.assertGreaterEqual(button["rect"]["width"], 44, item_label)
            self.assertGreaterEqual(button["rect"]["height"], 44, item_label)
            self.assertGreaterEqual(button["rect"]["left"], -0.5, item_label)
            self.assertLessEqual(button["rect"]["right"], width + 0.5, item_label)
            self.assertTrue(button["hitsSelf"], f"{item_label}: center hit failed")
        self.assertEqual(
            [button["destination"] for button in buttons[:4]],
            ["Dashboard", "Jobs", "Applications", "Review Queue"],
            label,
        )
        self.assertTrue(buttons[4]["hasExpanded"], label)
        self.assertTrue(buttons[4]["navLabel"].startswith("More"), label)

    def _assert_skip_link_visible(self, state, label, width, height):
        active = state["active"]
        self.assertIsNotNone(active, label)
        self.assertEqual(active["tag"], "A", label)
        self.assertEqual(active["label"], "Skip to main content", label)
        self.assertTrue(active["focusVisible"], label)
        self.assertGreater(active["rect"]["width"], 0, label)
        self.assertGreater(active["rect"]["height"], 0, label)
        self.assertGreaterEqual(active["rect"]["top"], 0, f"{label}: skip link hidden {active}")
        self.assertLessEqual(active["rect"]["bottom"], height + 0.5, f"{label}: skip link below viewport {active}")
        self.assertGreaterEqual(active["rect"]["left"], 0, label)
        self.assertLessEqual(active["rect"]["right"], width + 0.5, label)
        self.assertEqual(active["clippedBy"], [], f"{label}: skip link ring clipped {active}")
        self.assertTrue(active["hitsSelf"], f"{label}: skip link hit failed {active}")

    def test_mobile_bottom_nav_focus_ring_and_skip_navigation_order(self):
        external, writes, page_errors = [], [], []
        with tempfile.TemporaryDirectory(prefix="mjobs-bottom-nav-focus-67-") as directory:
            root = Path(directory)
            store, sock, origin, server, thread = self._start(root)
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height in VIEWPORTS:
                            for theme in THEMES:
                                for tab, slug in CORE_ROUTES:
                                    label = f"{slug}-{width}x{height}-{theme}"
                                    with self.subTest(route=slug, viewport=f"{width}x{height}", theme=theme):
                                        context, page, sample_external, sample_writes, sample_errors = self._open(
                                            browser, origin, width, height, theme,
                                        )
                                        try:
                                            # Keyboard Tab from an unfocused page lands on the skip link.
                                            page.keyboard.press("Tab")
                                            page.wait_for_timeout(120)
                                            skip_state = page.evaluate(STATE_JS)
                                            self._assert_skip_link_visible(skip_state, f"{label} skip", width, height)
                                            self._navigate(page, tab)
                                            initial = page.evaluate(STATE_JS)
                                            self._assert_nav_buttons(initial, label, width)

                                            page.locator(".skip-link").focus()
                                            page.wait_for_timeout(80)
                                            seen = []
                                            for step in range(5):
                                                page.keyboard.press("Tab")
                                                page.wait_for_timeout(70)
                                                state = page.evaluate(STATE_JS)
                                                self._assert_nav_focus_stop(state, f"{label} nav step {step + 1}", width, theme)
                                                seen.append(state["active"])
                                            self.assertEqual(
                                                [item["destination"] for item in seen[:4]],
                                                ["Dashboard", "Jobs", "Applications", "Review Queue"],
                                                label,
                                            )
                                            self.assertTrue(seen[4]["hasExpanded"], label)
                                            self.assertTrue(seen[4]["navLabel"].startswith("More"), label)
                                            # The existing raw order moves from the fifth nav stop into main.
                                            page.keyboard.press("Tab")
                                            page.wait_for_timeout(80)
                                            after_nav = page.evaluate(STATE_JS)
                                            self.assertTrue(after_nav["active"]["inMain"], label)
                                            self.assertFalse(after_nav["active"]["inNav"], label)

                                            # Documented bypass check: the existing skip link moves focus to
                                            # main and keeps the next Tab inside main rather than the nav.
                                            page.evaluate("window.scrollTo(0, 0)")
                                            page.locator(".skip-link").focus()
                                            page.wait_for_timeout(80)
                                            page.keyboard.press("Enter")
                                            page.wait_for_timeout(150)
                                            after_enter = page.evaluate(STATE_JS)
                                            self.assertEqual(after_enter["activeId"], "main-content", label)
                                            self.assertEqual(after_enter["activeTag"], "MAIN", label)
                                            self.assertTrue(after_enter["active"]["inMain"], label)
                                            page.keyboard.press("Tab")
                                            page.wait_for_timeout(100)
                                            after_skip_tab = page.evaluate(STATE_JS)
                                            self.assertTrue(after_skip_tab["active"]["inMain"], label)
                                            self.assertFalse(after_skip_tab["active"]["inNav"], label)

                                            self.assertEqual(sample_errors, [], label)
                                            self.assertEqual(sample_external, [], label)
                                            self.assertEqual(sample_writes, [], label)
                                            external.extend(sample_external)
                                            writes.extend(sample_writes)
                                            page_errors.extend(sample_errors)
                                        finally:
                                            context.close()

                        for width, height, theme in SHORT_HEIGHT_CASES:
                            label = f"dashboard-{width}x{height}-{theme}"
                            with self.subTest(route="dashboard-short-height", viewport=f"{width}x{height}", theme=theme):
                                context, page, sample_external, sample_writes, sample_errors = self._open(
                                    browser, origin, width, height, theme,
                                )
                                try:
                                    initial = page.evaluate(STATE_JS)
                                    self._assert_nav_buttons(initial, label, width)
                                    self.assertEqual(initial["nav"]["position"], "fixed", label)
                                    self.assertEqual(initial["header"]["position"], "sticky", label)
                                    self.assertGreaterEqual(initial["nav"]["rect"]["height"], 44, label)
                                    self.assertLessEqual(initial["nav"]["rect"]["height"], 56, label)
                                    self.assertGreaterEqual(
                                        initial["nav"]["rect"]["top"],
                                        initial["header"]["rect"]["bottom"] - 0.5,
                                        f"{label}: header overlaps fixed nav",
                                    )
                                    self.assertNotEqual(initial["rootScrollPaddingTop"], "auto", label)
                                    self.assertNotEqual(initial["rootScrollPaddingBottom"], "auto", label)
                                    page.locator(".skip-link").focus()
                                    page.wait_for_timeout(80)
                                    for step in range(5):
                                        page.keyboard.press("Tab")
                                        page.wait_for_timeout(70)
                                        state = page.evaluate(STATE_JS)
                                        self._assert_nav_focus_stop(state, f"{label} nav step {step + 1}", width, theme)
                                    page.evaluate("window.scrollTo(0, 220)")
                                    page.wait_for_timeout(100)
                                    scrolled = page.evaluate(STATE_JS)
                                    self.assertAlmostEqual(scrolled["header"]["rect"]["top"], 0, delta=0.5, msg=label)
                                    self.assertEqual(scrolled["nav"]["position"], "fixed", label)
                                    self.assertAlmostEqual(scrolled["nav"]["rect"]["bottom"], height, delta=0.5, msg=label)
                                    self.assertEqual(sample_errors, [], label)
                                    self.assertEqual(sample_external, [], label)
                                    self.assertEqual(sample_writes, [], label)
                                    external.extend(sample_external)
                                    writes.extend(sample_writes)
                                    page_errors.extend(sample_errors)
                                finally:
                                    context.close()
                    finally:
                        browser.close()
            finally:
                self._stop(store, sock, server, thread)
        self.assertEqual(external, [])
        self.assertEqual(writes, [])
        self.assertEqual(page_errors, [])


if __name__ == "__main__":
    unittest.main()
