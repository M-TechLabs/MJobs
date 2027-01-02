"""Focused Pipeline chip focus-outline clearance checks for UI/UX item 67.

Runs headless Chromium against built apps/web/dist using the existing isolated
SQLite Pipeline fixture and loopback-only FastAPI server. Verifies wrapped and
inline stage filter chips keep their full 3px outline clear of sibling chips in
forward and reverse keyboard order, both themes, mobile 320/390 and desktop,
while preserving wrapped layout, button semantics, pointer activation and zero
horizontal overflow. No external request or persistent process is started.
"""
from __future__ import annotations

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
from tests.browser.test_pipeline_layout_67 import _seed


ROOT = Path(__file__).resolve().parents[2]
VIEWPORTS = ((320, 800), (320, 844), (390, 844), (1440, 900))
THEMES = ("light", "dark")
CHIP_SELECTOR = ".pipeline-workbench .pipeline-stage-count-item"

_STATE_JS = """() => {
  const el = document.activeElement;
  if (!el) return null;
  const chips = [...document.querySelectorAll('.pipeline-workbench .pipeline-stage-count-item')];
  const rectOf = element => {
    const r = element.getBoundingClientRect();
    return { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height };
  };
  const style = getComputedStyle(el);
  const rect = rectOf(el);
  const outlineWidth = parseFloat(style.outlineWidth) || 0;
  const outlineOffset = parseFloat(style.outlineOffset) || 0;
  const outlineOverhang = style.outlineStyle !== 'none'
    ? outlineWidth + Math.max(0, outlineOffset) : 0;
  const expanded = {
    left: rect.left - outlineOverhang,
    top: rect.top - outlineOverhang,
    right: rect.right + outlineOverhang,
    bottom: rect.bottom + outlineOverhang,
  };
  const siblings = chips.filter(chip => chip !== el).map(chip => ({
    text: (chip.textContent || '').replace(/\\s+/g, ' ').trim(),
    rect: rectOf(chip),
  }));
  const overlaps = siblings.filter(sibling =>
    expanded.left < sibling.rect.right - 0.5
    && expanded.right > sibling.rect.left + 0.5
    && expanded.top < sibling.rect.bottom - 0.5
    && expanded.bottom > sibling.rect.top + 0.5
  ).map(sibling => sibling.text);
  const clippedBy = [];
  let ancestor = el.parentElement;
  while (ancestor) {
    const ancestorStyle = getComputedStyle(ancestor);
    const clipX = ancestorStyle.overflowX !== 'visible';
    const clipY = ancestorStyle.overflowY !== 'visible';
    if (clipX || clipY) {
      const box = ancestor.getBoundingClientRect();
      if ((clipX && (expanded.left < box.left - 0.5 || expanded.right > box.right + 0.5))
          || (clipY && (expanded.top < box.top - 0.5 || expanded.bottom > box.bottom + 0.5))) {
        clippedBy.push({
          tag: ancestor.tagName,
          className: typeof ancestor.className === 'string' ? ancestor.className : '',
          overflowX: ancestorStyle.overflowX,
          overflowY: ancestorStyle.overflowY,
        });
      }
    }
    ancestor = ancestor.parentElement;
  }
  const header = document.querySelector('.app-topbar');
  const headerStyle = header ? getComputedStyle(header) : null;
  const headerSticky = !!header && !!headerStyle
    && (headerStyle.position === 'sticky' || headerStyle.position === 'fixed');
  const headerBottom = headerSticky ? header.getBoundingClientRect().bottom : 0;
  const bottom = document.querySelector('.mobile-bottom-nav');
  const bottomStyle = bottom ? getComputedStyle(bottom) : null;
  const bottomRect = bottom ? bottom.getBoundingClientRect() : null;
  const bottomVisible = !!bottom && !!bottomStyle
    && bottomStyle.display !== 'none' && bottomRect.height > 0;
  const bottomNavTop = bottomVisible ? bottomRect.top : null;
  const counts = document.querySelector('.pipeline-workbench .pipeline-stage-counts');
  const countsStyle = counts ? getComputedStyle(counts) : null;
  const hit = document.elementFromPoint(
    Math.min(Math.max(rect.left + rect.width / 2, 0), innerWidth - 0.5),
    Math.min(Math.max(rect.top + rect.height / 2, 0), innerHeight - 0.5),
  );
  return {
    tag: el.tagName,
    type: el.getAttribute('type'),
    text: (el.textContent || '').replace(/\\s+/g, ' ').trim(),
    isChip: el.matches('.pipeline-stage-count-item'),
    ariaPressed: el.getAttribute('aria-pressed'),
    focusVisible: el.matches(':focus-visible'),
    outlineStyle: style.outlineStyle,
    outlineWidth,
    outlineOffset,
    outlineColor: style.outlineColor,
    rect,
    expanded,
    overlaps,
    clippedBy,
    headerSticky,
    headerBottom,
    bottomVisible,
    bottomNavTop,
    scrollX: window.scrollX,
    scrollY: window.scrollY,
    innerWidth,
    innerHeight,
    overflowX: document.documentElement.scrollWidth - innerWidth,
    countsWrap: countsStyle ? countsStyle.flexWrap : null,
    countsOverflow: counts ? counts.scrollWidth - counts.clientWidth : null,
    hitSelf: !!hit && (hit === el || el.contains(hit)),
    rowTops: [...new Set(chips.map(chip => Math.round(chip.getBoundingClientRect().top)))],
  };
}"""


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class PipelineChipOutline67BrowserTests(unittest.TestCase):
    def _open_pipeline(self, browser, origin, width, height, theme):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            reduced_motion="reduce",
            service_workers="block",
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile','fixture');"
            "localStorage.setItem('mjobs-theme',%r);"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
            % theme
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
        navigate_to_tab(page, "Pipeline")
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(300)
        page.wait_for_function(
            "() => !document.querySelector('.pipeline-workbench[aria-busy=\"true\"]')"
        )
        page.wait_for_selector(CHIP_SELECTOR)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(100)
        return context, page, external, writes, page_errors

    def _assert_focus_clear(self, state, label, width):
        self.assertTrue(state["isChip"], f"{label}: focus left the Pipeline chip: {state}")
        self.assertEqual(state["tag"], "BUTTON", f"{label}: chip lost button semantics: {state}")
        self.assertEqual(state["type"], "button", f"{label}: chip lost type=button: {state}")
        self.assertIn(state["ariaPressed"], ("true", "false"), f"{label}: chip lost aria-pressed: {state}")
        self.assertTrue(state["focusVisible"], f"{label}: chip was not keyboard focus-visible: {state}")
        self.assertEqual(state["outlineStyle"], "solid", f"{label}: chip focus outline is not solid: {state}")
        self.assertEqual(state["outlineWidth"], 3, f"{label}: chip focus outline is not 3px: {state}")
        self.assertNotIn(
            state["outlineColor"], ("rgba(0, 0, 0, 0)", "transparent"),
            f"{label}: chip focus outline is transparent: {state}",
        )
        self.assertEqual(state["overlaps"], [], f"{label}: chip outline overlaps a sibling: {state}")
        self.assertEqual(state["clippedBy"], [], f"{label}: chip outline is clipped by an ancestor: {state}")
        self.assertGreaterEqual(state["expanded"]["left"], -0.5, f"{label}: outline clipped at left: {state}")
        self.assertLessEqual(
            state["expanded"]["right"], state["innerWidth"] + 0.5,
            f"{label}: outline clipped at right: {state}",
        )
        if state["headerSticky"] and state["headerBottom"] > 0:
            self.assertGreaterEqual(
                state["expanded"]["top"], state["headerBottom"] - 0.5,
                f"{label}: outline hidden behind sticky topbar: {state}",
            )
        if state["bottomVisible"]:
            self.assertLessEqual(
                state["expanded"]["bottom"], state["bottomNavTop"] + 0.5,
                f"{label}: outline clipped by fixed bottom nav: {state}",
            )
        self.assertEqual(state["scrollX"], 0, f"{label}: horizontal scroll after focus: {state}")
        self.assertLessEqual(state["overflowX"], 0.5, f"{label}: page overflows horizontally: {state}")
        self.assertTrue(state["hitSelf"], f"{label}: focused chip center is not hittable: {state}")
        self.assertEqual(state["countsWrap"], "wrap", f"{label}: chip strip no longer wraps: {state}")
        self.assertLessEqual(state["countsOverflow"], 1, f"{label}: chip strip scrolls horizontally: {state}")
        if width == 320:
            self.assertGreaterEqual(len(state["rowTops"]), 2, f"{label}: 320px chips did not wrap: {state}")

    def _pointer_toggle(self, page, text, stage_value, label):
        chip = page.locator(CHIP_SELECTOR, has_text=text)
        self.assertEqual(chip.count(), 1, label)
        chip.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
        page.wait_for_timeout(100)
        box = chip.bounding_box()
        self.assertIsNotNone(box, f"{label}: missing chip box")
        center = {"x": box["x"] + box["width"] / 2, "y": box["y"] + box["height"] / 2}
        self.assertTrue(
            page.evaluate(
                """({x, y, text}) => {
                  const hit = document.elementFromPoint(x, y);
                  const chip = hit ? hit.closest('.pipeline-stage-count-item') : null;
                  return !!chip && chip.textContent.replace(/\\s+/g, ' ').trim().startsWith(text);
                }""",
                {"x": center["x"], "y": center["y"], "text": text},
            ),
            f"{label}: pointer center missed {text}",
        )
        select = page.locator('.pipeline-workbench select[aria-label="Group by readiness"]')
        page.mouse.click(center["x"], center["y"])
        self.assertEqual(chip.get_attribute("aria-pressed"), "true", f"{label}: pointer click did not press {text}")
        self.assertEqual(select.input_value(), stage_value, f"{label}: pointer click did not filter {text}")
        page.mouse.click(center["x"], center["y"])
        self.assertEqual(chip.get_attribute("aria-pressed"), "false", f"{label}: second click did not clear {text}")
        self.assertEqual(select.input_value(), "ALL", f"{label}: second click did not restore ALL")
        self.assertLessEqual(
            page.evaluate("document.documentElement.scrollWidth - window.innerWidth"), 0.5,
            f"{label}: pointer activation introduced horizontal overflow",
        )

    def test_wrapped_chip_outline_clearance_all_viewports_themes_and_directions(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-pipeline-chip-outline-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'pipeline-chip-outline.db').as_posix()}")
            sock = None
            server = None
            thread = None
            try:
                _seed(store)
                app = create_app(
                    store, "http://127.0.0.1:1", root, "redis://127.0.0.1:1/0",
                    operation_mode="FIXTURE",
                )
                sock = bound_browser_socket()
                origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level="error", access_log=False, timeout_graceful_shutdown=3,
                ))
                thread = threading.Thread(
                    target=server.run, kwargs={"sockets": [sock]}, daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated Pipeline chip-outline API did not start")
                    time.sleep(0.02)

                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height in VIEWPORTS:
                            for theme in THEMES:
                                label = f"pipeline-{width}x{height}-{theme}"
                                with self.subTest(viewport=f"{width}x{height}", theme=theme):
                                    context, page, external, writes, page_errors = self._open_pipeline(
                                        browser, origin, width, height, theme,
                                    )
                                    try:
                                        self.assertEqual(page.locator(CHIP_SELECTOR).count(), 3, label)
                                        page.locator(".skip-link").focus()
                                        forward_order = []
                                        forward_states = {}
                                        for _ in range(80):
                                            page.keyboard.press("Tab")
                                            page.wait_for_timeout(20)
                                            state = page.evaluate(_STATE_JS)
                                            if not state or not state["isChip"]:
                                                continue
                                            key = state["text"]
                                            self._assert_focus_clear(state, f"{label} forward {key}", width)
                                            if key not in forward_states:
                                                forward_states[key] = state
                                                forward_order.append(key)
                                            if len(forward_states) == 3:
                                                break
                                        self.assertEqual(len(forward_states), 3, f"{label}: forward chips {forward_order}")

                                        page.keyboard.press("Tab")
                                        page.wait_for_timeout(20)
                                        backward_order = []
                                        backward_states = {}
                                        for _ in range(10):
                                            page.keyboard.press("Shift+Tab")
                                            page.wait_for_timeout(20)
                                            state = page.evaluate(_STATE_JS)
                                            if not state or not state["isChip"]:
                                                continue
                                            key = state["text"]
                                            self._assert_focus_clear(state, f"{label} backward {key}", width)
                                            if key not in backward_states:
                                                backward_states[key] = state
                                                backward_order.append(key)
                                            if len(backward_states) == 3:
                                                break
                                        self.assertEqual(set(backward_states), set(forward_states), label)
                                        self.assertEqual(
                                            backward_order, list(reversed(forward_order)),
                                            f"{label}: reverse chip order {backward_order} vs {forward_order}",
                                        )

                                        self._pointer_toggle(page, "Needs review", "NEEDS_REVIEW", label)
                                        self._pointer_toggle(page, "Ready to prepare", "READY_TO_PREPARE", label)
                                        self.assertEqual(external, [], f"{label}: external requests {external}")
                                        self.assertEqual(writes, [], f"{label}: write requests {writes}")
                                        self.assertEqual(page_errors, [], f"{label}: page errors {page_errors}")
                                    finally:
                                        context.close()
                    finally:
                        browser.close()
            finally:
                if server is not None:
                    server.should_exit = True
                if thread is not None:
                    thread.join(timeout=5)
                if sock is not None:
                    sock.close()
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
