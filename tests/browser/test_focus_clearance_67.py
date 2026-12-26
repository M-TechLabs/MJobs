"""Mounted keyboard and pointer focus-clearance coverage for item 67.

Verifies the shared mobile scroll-padding focus clearance around sticky chrome
and the fixed bottom navigation for Applications, Pipeline and Profile.
"""
from pathlib import Path
from copy import deepcopy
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
from tests.browser.test_pipeline_layout_67 import _seed
import tests.browser.test_source_relationship_graph as _source_graph_tests


ROOT = Path(__file__).resolve().parents[2]
PROFILE_ID = "fixture"
VIEWPORTS = [(320, 800), (320, 844), (390, 844), (1440, 900)]
THEMES = ("light", "dark")

STATE_JS = """(route) => {
  const el = document.activeElement;
  if (!el || el === document.body) return {
    tag: 'BODY', targetKey: null, inShell: false,
    overflowX: document.documentElement.scrollWidth - innerWidth,
    innerWidth, innerHeight,
  };
  const text = (el.textContent || '').replace(/\\s+/g, ' ').trim();
  const r = el.getBoundingClientRect();
  const style = getComputedStyle(el);
  const header = document.querySelector('.app-topbar');
  const headerStyle = header ? getComputedStyle(header) : null;
  const headerSticky = !!header && (headerStyle.position === 'sticky' || headerStyle.position === 'fixed');
  const headerBottom = headerSticky ? header.getBoundingClientRect().bottom : 0;
  const bottom = document.querySelector('.mobile-bottom-nav');
  const bottomStyle = bottom ? getComputedStyle(bottom) : null;
  const bottomRect = bottom ? bottom.getBoundingClientRect() : null;
  const bottomVisible = !!bottom && bottomStyle.display !== 'none' && bottomRect.height > 0;
  const bottomNavTop = bottomVisible ? bottomRect.top : null;
  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  const outlineWidth = parseFloat(style.outlineWidth) || 0;
  const outlineOffset = parseFloat(style.outlineOffset) || 0;
  const outlineOverhang = style.outlineStyle !== 'none' ? outlineWidth + Math.max(0, outlineOffset) : 0;
  let targetKey = null;
  if (route === 'applications' && el.matches('.app-view-btn')) {
    targetKey = 'view:' + text;
  } else if (route === 'pipeline' && el.matches('.pipeline-stage-count-item') && text.startsWith('Ready to prepare')) {
    targetKey = 'stage:' + text;
  } else if (route === 'pipeline' && el.matches('.pipeline-diagnostics > summary')) {
    targetKey = 'summary:' + text;
  } else if (route === 'profile' && el.matches('.profile-record-head button') && text === 'Remove') {
    const removes = [...document.querySelectorAll('.profile-record-head button')]
      .filter(button => button.textContent.trim() === 'Remove');
    targetKey = 'remove:' + removes.indexOf(el);
  } else if (route === 'sources' && el.matches('.source-relationship-links button')) {
    const relationships = [...document.querySelectorAll('.source-relationship-links button')];
    targetKey = 'relationship:' + relationships.indexOf(el);
  }
  const inShell = !!el.closest('.app-topbar, .mobile-bottom-nav, .skip-link, .sidebar, dialog, .more-sheet');
  const inGraph = !!el.closest('.source-relationship-map, .source-relationship-graph-grid');
  return {
    tag: el.tagName,
    text: text.slice(0, 100),
    className: typeof el.className === 'string' ? el.className : '',
    targetKey,
    inShell,
    inGraph,
    rect: { top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height },
    headerSticky,
    headerBottom,
    bottomVisible,
    bottomNavTop,
    outlineStyle: style.outlineStyle,
    outlineWidth: outlineWidth,
    outlineOffset: outlineOffset,
    outlineColor: style.outlineColor,
    outlineOverhang,
    hitsSelf: !!hit && (hit === el || el.contains(hit)),
    hitTag: hit ? hit.tagName : null,
    hitText: hit ? (hit.closest('button,summary,a,label')?.textContent || hit.className || hit.tagName).toString().replace(/\\s+/g, ' ').trim().slice(0, 60) : null,
    scrollY,
    scrollX,
    innerWidth,
    innerHeight,
    overflowX: document.documentElement.scrollWidth - innerWidth,
    focusVisible: el.matches(':focus-visible'),
  };
}"""

EXPECTED_JS = """(route) => {
  const textOf = el => (el.textContent || '').replace(/\\s+/g, ' ').trim();
  if (route === 'applications') {
    return [...document.querySelectorAll('.app-view-btn')].map(el => 'view:' + textOf(el));
  }
  if (route === 'pipeline') {
    const keys = [];
    for (const el of document.querySelectorAll('.pipeline-stage-count-item')) {
      const text = textOf(el);
      if (text.startsWith('Ready to prepare')) keys.push('stage:' + text);
    }
    for (const el of document.querySelectorAll('.pipeline-diagnostics > summary')) {
      keys.push('summary:' + textOf(el));
    }
    return keys;
  }
  if (route === 'sources') {
    return [...document.querySelectorAll('.source-relationship-links button')]
      .map((el, index) => 'relationship:' + index);
  }
  return [...document.querySelectorAll('.profile-record-head button')]
    .filter(el => textOf(el) === 'Remove')
    .map((el, index) => 'remove:' + index);
}"""


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class FocusClearance67BrowserTests(unittest.TestCase):
    def _open_route(self, browser, origin, route, width, height, theme):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            reduced_motion="reduce",
            service_workers="block",
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile', %r);"
            "localStorage.setItem('mjobs-theme', %r);"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:%s', '1');"
            % (PROFILE_ID, theme, PROFILE_ID)
        )
        external = []
        writes = []
        page_errors = []

        def local_only(router):
            parsed = urlsplit(router.request.url)
            if parsed.netloc != urlsplit(origin).netloc:
                external.append(router.request.url)
                router.abort()
                return
            if router.request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((router.request.method, parsed.path))
            router.continue_()

        context.route("**/*", local_only)
        page = context.new_page()
        page.set_default_timeout(15000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.goto(origin, wait_until="domcontentloaded")
        tab_name = {"applications": "Applications", "pipeline": "Pipeline", "profile": "Profile", "sources": "Sources"}[route]
        if route == "sources" and width <= 780:
            more = page.locator("nav.mobile-bottom-nav button[aria-expanded]")
            if more.count():
                if more.get_attribute("aria-expanded") != "true":
                    more.click()
                page.locator('button.more-sheet-item[data-navigation-anchor="sources"]').click()
            else:
                navigate_to_tab(page, tab_name)
        else:
            navigate_to_tab(page, tab_name)
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        if route == "applications":
            page.wait_for_selector(".applications-screen .app-view-btn")
        elif route == "pipeline":
            page.wait_for_function(
                "() => !document.querySelector('.pipeline-workbench[aria-busy=\"true\"]')"
            )
            page.wait_for_selector(".pipeline-workbench .pipeline-stage-count-item")
        elif route == "profile":
            page.wait_for_selector(".profile-ledger .profile-section-nav")
            page.wait_for_selector(".profile-record-head button")
        else:
            page.wait_for_selector(".source-relationship-graph")
            page.wait_for_function(
                "() => document.querySelectorAll('.source-relationship-links button').length > 0"
            )
            page.locator(".source-relationship-graph > summary").click()
            page.wait_for_selector(".source-relationship-links button", state="visible")
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(100)
        return context, page, external, writes, page_errors

    def _assert_clear(self, state, label, require_outline=False):
        self.assertIsNotNone(state.get("targetKey"), f"{label}: missing target key: {state}")
        self.assertEqual(state["rect"]["width"] > 0 and state["rect"]["height"] > 0, True, state)
        self.assertGreaterEqual(state["rect"]["left"], -0.5, state)
        self.assertLessEqual(state["rect"]["right"], state["innerWidth"] + 0.5, state)
        self.assertLessEqual(state["overflowX"], 0.5, state)
        self.assertTrue(state["hitsSelf"], f"{label}: center hit is {state.get('hitText')}: {state}")
        if state["headerSticky"] and state["headerBottom"] > 0:
            self.assertGreaterEqual(
                state["rect"]["top"] + 0.5, state["headerBottom"],
                f"{label}: focus hidden behind sticky topbar: {state}",
            )
        if state["bottomVisible"]:
            self.assertLessEqual(
                state["rect"]["bottom"] + state["outlineOverhang"], state["bottomNavTop"] + 0.5,
                f"{label}: focus clipped by fixed bottom nav: {state}",
            )
        if require_outline:
            self.assertEqual(state["outlineStyle"], "solid", state)
            self.assertGreaterEqual(state["outlineWidth"], 3, state)
            self.assertNotEqual(state["outlineColor"], "rgba(0, 0, 0, 0)", state)

    def _assert_non_shell_clear(self, state, label):
        if state.get("inShell", False) or state.get("inGraph", False) or state.get("tag") == "BODY":
            return
        self.assertLessEqual(state["overflowX"], 0.5, f"{label} overflow: {state}")
        self.assertGreaterEqual(state["rect"]["left"], -0.5, state)
        self.assertLessEqual(state["rect"]["right"], state["innerWidth"] + 0.5, state)
        self.assertTrue(state["hitsSelf"], f"{label}: non-shell center hit is {state.get('hitText')}: {state}")
        if state["headerSticky"] and state["headerBottom"] > 0:
            self.assertGreaterEqual(
                state["rect"]["top"] + 0.5, state["headerBottom"],
                f"{label}: non-shell focus hidden behind sticky topbar: {state}",
            )
        if state["bottomVisible"]:
            self.assertLessEqual(
                state["rect"]["bottom"] + state["outlineOverhang"], state["bottomNavTop"] + 0.5,
                f"{label}: non-shell focus clipped by fixed bottom nav: {state}",
            )

    def _forward_and_backward(self, page, route, label):
        expected = page.evaluate(EXPECTED_JS, route)
        self.assertGreater(len(expected), 0, f"{label}: no expected targets")
        expected_set = set(expected)
        page.locator(".skip-link").focus()
        forward = {}
        order = []
        total_steps = 0
        for _ in range(190):
            page.keyboard.press("Tab")
            total_steps += 1
            page.wait_for_timeout(18)
            state = page.evaluate(STATE_JS, route)
            self._assert_non_shell_clear(state, f"{label} forward step {total_steps}")
            key = state.get("targetKey")
            if key:
                self._assert_clear(state, f"{label} forward {key}", require_outline=True)
                if key not in forward:
                    forward[key] = state
                    order.append(key)
                if expected_set.issubset(forward):
                    break
        self.assertEqual(set(expected), set(forward), f"{label}: forward targets missing: {expected} vs {order}")

        backward = {}
        reverse_order = []
        if order:
            current = page.evaluate(STATE_JS, route)
            current_key = current.get("targetKey")
            if current_key:
                backward[current_key] = current
                reverse_order.append(current_key)
        steps = 0
        while not expected_set.issubset(backward) and steps < 190:
            page.keyboard.press("Shift+Tab")
            steps += 1
            page.wait_for_timeout(18)
            state = page.evaluate(STATE_JS, route)
            self._assert_non_shell_clear(state, f"{label} backward step {steps}")
            key = state.get("targetKey")
            if key:
                self._assert_clear(state, f"{label} backward {key}", require_outline=True)
                if key not in backward:
                    backward[key] = state
                    reverse_order.append(key)
        self.assertEqual(set(expected), set(backward), f"{label}: backward targets missing: {expected} vs {reverse_order}")
        self.assertEqual(reverse_order, list(reversed(order)), f"{label}: backward order {reverse_order} vs {order}")

    def _pointer_click(self, page, locator, label):
        locator.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
        page.wait_for_timeout(100)
        box = locator.bounding_box()
        self.assertIsNotNone(box, f"{label}: no bounding box")
        center = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
        hit = page.evaluate(
            """({x, y, label}) => {
              const hit = document.elementFromPoint(x, y);
              const el = [...document.querySelectorAll('*')].find(candidate =>
                (candidate.textContent || '').replace(/\\s+/g, ' ').trim() === label);
              return { hitText: hit ? (hit.textContent || hit.className || hit.tagName).toString().replace(/\\s+/g, ' ').trim().slice(0, 80) : null };
            }""",
            {"x": center["x"], "y": center["y"], "label": label},
        )
        self.assertIsNotNone(hit["hitText"], hit)
        page.mouse.click(center["x"], center["y"])
        page.wait_for_timeout(120)

    def _pointer_checks(self, page, route, label):
        if route == "applications":
            board = page.locator(".app-view-btn", has_text="Board view")
            self._pointer_click(page, board, f"{label} Board view")
            self.assertEqual(board.get_attribute("aria-pressed"), "true")
            list_button = page.locator(".app-view-btn", has_text="List view")
            self._pointer_click(page, list_button, f"{label} List view")
            self.assertEqual(list_button.get_attribute("aria-pressed"), "true")
        elif route == "pipeline":
            summary = page.locator(".pipeline-diagnostics summary").first
            details = page.locator(".pipeline-diagnostics").first
            self._pointer_click(page, summary, f"{label} readiness summary")
            self.assertTrue(details.evaluate("el => el.open"))
            self._pointer_click(page, summary, f"{label} readiness summary close")
            self.assertFalse(details.evaluate("el => el.open"))
            stage = page.locator(".pipeline-stage-count-item", has_text="Ready to prepare")
            self._pointer_click(page, stage, f"{label} Ready to prepare stage")
            self.assertEqual(stage.get_attribute("aria-pressed"), "true")
            self._pointer_click(page, stage, f"{label} Ready to prepare stage clear")
            self.assertEqual(stage.get_attribute("aria-pressed"), "false")
        elif route == "profile":
            removes = page.locator(".profile-record-head button", has_text="Remove")
            before = removes.count()
            self.assertGreater(before, 0)
            self._pointer_click(page, removes.nth(before - 1), f"{label} Profile Remove")
            self.assertEqual(page.locator(".profile-record-head button", has_text="Remove").count(), before - 1)
            self.assertIn("Unsaved changes", page.locator(".profile-status-row").inner_text())
        else:
            relationships = page.locator(".source-relationship-links button")
            before = relationships.count()
            self.assertGreater(before, 0)
            last = relationships.last
            self._pointer_click(page, last, f"{label} last relationship list button")
            self.assertEqual(last.get_attribute("aria-pressed"), "true")
            self.assertIn("Relationship", page.locator(".source-relationship-details").inner_text())

    def test_forward_backward_keyboard_and_pointer_focus_clearance_all_routes(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-focus-clearance-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'focus-clearance.db').as_posix()}")
            _seed(store)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(
                store, origin, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated focus-clearance API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for route in ("applications", "pipeline", "profile"):
                            for width, height in VIEWPORTS:
                                for theme in THEMES:
                                    label = f"{route}-{width}x{height}-{theme}"
                                    with self.subTest(route=route, viewport=f"{width}x{height}", theme=theme):
                                        context, page, external, writes, page_errors = self._open_route(
                                            browser, origin, route, width, height, theme,
                                        )
                                        try:
                                            self.assertEqual(
                                                page.evaluate("document.documentElement.dataset.theme"), theme,
                                            )
                                            initial = page.evaluate(STATE_JS, route)
                                            self.assertLessEqual(initial["overflowX"], 0.5, label)
                                            safety = page.locator(".persistent-safety")
                                            self.assertTrue(safety.is_visible(), label)
                                            safety_text = safety.inner_text()
                                            self.assertIn("Manual review only", safety_text, label)
                                            self.assertIn("External submission OFF", safety_text, label)
                                            if route == "pipeline":
                                                self.assertIn(
                                                    "Queue acceptance is not employer submission or confirmation.",
                                                    page.locator(".pipeline-workbench").inner_text(),
                                                )
                                            self._forward_and_backward(page, route, label)
                                            self._pointer_checks(page, route, label)
                                            self.assertEqual(page.evaluate("document.documentElement.scrollWidth - window.innerWidth"), 0, label)
                                            self.assertEqual(page_errors, [], label)
                                            self.assertEqual(external, [], label)
                                            self.assertEqual(writes, [], label)
                                        finally:
                                            context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()

    def test_sources_relationship_list_last_button_focus_clearance(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-focus-clearance-sources-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'sources-focus.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode("FIXTURE")
            store.save_profile(deepcopy(PROFILE))
            store.save_profile({
                **deepcopy(PROFILE),
                "id": "other",
                "name": "Other Synthetic Profile",
                "email": "other@example.test",
            })
            _source_graph_tests.SourceRelationshipGraphBrowserTests._seed_graph(store)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(
                store, origin, root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )
            server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            try:
                thread.start()
                deadline = time.monotonic() + 15
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Sources focus-clearance API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height in VIEWPORTS:
                            for theme in THEMES:
                                label = f"sources-{width}x{height}-{theme}"
                                with self.subTest(viewport=f"{width}x{height}", theme=theme):
                                    context, page, external, writes, page_errors = self._open_route(
                                        browser, origin, "sources", width, height, theme,
                                    )
                                    try:
                                        self.assertEqual(
                                            page.evaluate("document.documentElement.dataset.theme"), theme,
                                        )
                                        initial = page.evaluate(STATE_JS, "sources")
                                        self.assertLessEqual(initial["overflowX"], 0.5, label)
                                        safety = page.locator(".persistent-safety")
                                        self.assertTrue(safety.is_visible(), label)
                                        safety_text = safety.inner_text()
                                        self.assertIn("Manual review only", safety_text, label)
                                        self.assertIn("External submission OFF", safety_text, label)
                                        self._forward_and_backward(page, "sources", label)
                                        self._pointer_checks(page, "sources", label)
                                        self.assertEqual(
                                            page.evaluate("document.documentElement.scrollWidth - window.innerWidth"), 0, label,
                                        )
                                        self.assertEqual(page_errors, [], label)
                                        self.assertEqual(external, [], label)
                                        self.assertEqual(writes, [], label)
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
