"""Focused desktop shell coverage for sidebar safety visibility (item 67)."""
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
from services.career_profile.story_bank import create_story
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]

MEASURE = r"""
() => {
  const rect = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return {top:r.top, bottom:r.bottom, left:r.left, right:r.right,
            width:r.width, height:r.height, position:s.position, overflowY:s.overflowY};
  };
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0 || r.top < 0 || r.bottom > innerHeight ||
        r.left < 0 || r.right > innerWidth) return false;
    const x = Math.min(innerWidth - 1, Math.max(0, r.left + r.width / 2));
    const y = Math.min(innerHeight - 1, Math.max(0, r.top + r.height / 2));
    const hit = document.elementFromPoint(x, y);
    return Boolean(hit && (hit === el || el.contains(hit) || hit.contains(el)));
  };
  const sidebar = document.querySelector('.sidebar');
  const sideNote = document.querySelector('.sidebar > .side-note');
  const sideNoteP = document.querySelector('.sidebar > .side-note p');
  const sideNoteStatus = document.querySelector('.sidebar > .side-note .status');
  const topSafety = document.querySelector('.app-topbar .persistent-safety');
  const nav = document.querySelector('.sidebar > nav');
  const tools = document.querySelector('.sidebar > .workspace-tools');
  return {
    scrollY: window.scrollY,
    innerHeight, innerWidth,
    sidebar: rect(sidebar),
    sidebarScrollHeight: sidebar ? sidebar.scrollHeight : null,
    sidebarClientHeight: sidebar ? sidebar.clientHeight : null,
    sideNote: rect(sideNote), sideNoteP: rect(sideNoteP), sideNoteStatus: rect(sideNoteStatus),
    sideNotePText: sideNoteP ? sideNoteP.innerText.replace(/\s+/g, ' ').trim() : '',
    sideNoteVisible: visible(sideNoteP),
    sideNoteStatusVisible: visible(sideNoteStatus),
    topSafety: rect(topSafety), topSafetyVisible: visible(topSafety),
    nav: rect(nav), navOverflow: nav ? getComputedStyle(nav).overflowY : null,
    navScrollHeight: nav ? nav.scrollHeight : null, navClientHeight: nav ? nav.clientHeight : null,
    tools: rect(tools), toolsOpen: tools ? tools.hasAttribute('open') : null,
    toolsOverflow: tools ? getComputedStyle(tools).overflowY : null,
    toolsScrollHeight: tools ? tools.scrollHeight : null,
    toolsClientHeight: tools ? tools.clientHeight : null,
  };
}
"""

FOCUS_STATE = r"""
() => {
  const el = document.activeElement;
  const rect = (node) => {
    if (!node) return null;
    const r = node.getBoundingClientRect();
    return {top:r.top, bottom:r.bottom, left:r.left, right:r.right,
            width:r.width, height:r.height};
  };
  const visible = (node) => {
    if (!node) return false;
    const r = node.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const x = Math.min(innerWidth - 1, Math.max(0, r.left + r.width / 2));
    const y = Math.min(innerHeight - 1, Math.max(0, r.top + r.height / 2));
    const hit = document.elementFromPoint(x, y);
    return Boolean(hit && (hit === node || node.contains(hit) || hit.contains(node)));
  };
  const style = getComputedStyle(el);
  const outlineWidth = parseFloat(style.outlineWidth) || 0;
  const outlineOffset = parseFloat(style.outlineOffset) || 0;
  const outer = outlineWidth > 0 && style.outlineStyle !== 'none'
    ? Math.max(0, outlineOffset + outlineWidth) : 0;
  const elRect = el.getBoundingClientRect();
  const outlineRect = outer ? {
    top: elRect.top - outer, bottom: elRect.bottom + outer,
    left: elRect.left - outer, right: elRect.right + outer,
  } : rect(el);
  const scrollParent = el.closest('.sidebar > nav, .sidebar > .workspace-tools');
  const clip = scrollParent ? rect(scrollParent) : null;
  const clipped = clip && outlineRect ? {
    top: Math.max(0, clip.top - outlineRect.top),
    bottom: Math.max(0, outlineRect.bottom - clip.bottom),
    left: Math.max(0, clip.left - outlineRect.left),
    right: Math.max(0, outlineRect.right - clip.right),
  } : null;
  const hex = getComputedStyle(document.documentElement).getPropertyValue('--color-focus').trim();
  const focusRgb = hex.startsWith('#')
    ? `rgb(${parseInt(hex.slice(1, 3), 16)}, ${parseInt(hex.slice(3, 5), 16)}, ${parseInt(hex.slice(5, 7), 16)})`
    : hex;
  const p = document.querySelector('.sidebar > .side-note p');
  const status = document.querySelector('.sidebar > .side-note .status');
  return {
    tag: el.tagName,
    text: (el.innerText || el.getAttribute('aria-label') || '').trim().replace(/\s+/g, ' ').slice(0, 100),
    focusVisible: el.matches(':focus-visible'),
    outlineStyle: style.outlineStyle,
    outlineWidth,
    outlineOffset,
    outlineColor: style.outlineColor,
    focusRgb,
    elementRect: rect(el),
    outlineRect,
    clip,
    clipped,
    scrollY: window.scrollY,
    safety: {
      pText: p ? p.innerText.replace(/\s+/g, ' ').trim() : null,
      pVisible: visible(p),
      statusVisible: visible(status),
    },
  };
}
"""


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class DesktopSidebarSafetyBrowserTests(unittest.TestCase):
    def _seed_store(self, root):
        store = Store(f"sqlite:///{(root / 'desktop-shell.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode("PERSONAL")
        store.save_profile(dict(PROFILE))
        create_story(store, PROFILE["id"], {
            "kind": "STAR_STORY",
            "title": "Synthetic desktop sidebar story",
            "text": "Synthetic situation task action result for layout review. " * 20,
            "fact_ids": ["python"],
            "tags": ["synthetic"],
            "allowed_uses": ["RESUME", "COVER_LETTER"],
        })
        for index in range(3):
            create_story(store, PROFILE["id"], {
                "kind": "ACCOMPLISHMENT",
                "title": f"Synthetic desktop story {index + 2}",
                "text": "Synthetic accomplishment text for scrolling review. " * 16,
                "fact_ids": ["sql"],
                "tags": ["synthetic"],
                "allowed_uses": ["RESUME"],
            })
        return store

    def test_workspace_tools_open_keeps_sidebar_safety_visible_at_1440(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-desktop-shell-") as directory:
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
                        self.fail("Isolated desktop shell API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for scheme in ("light", "dark"):
                            context = browser.new_context(
                                viewport={"width": 1440, "height": 900},
                                color_scheme=scheme, reduced_motion="reduce",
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
                            closed = page.evaluate(MEASURE)
                            self.assertFalse(closed["toolsOpen"])
                            self.assertTrue(closed["sideNoteVisible"], closed)
                            self.assertTrue(closed["sideNoteStatusVisible"], closed)
                            self.assertEqual(
                                closed["sideNotePText"],
                                "Manual review only External submission OFF",
                            )
                            self.assertTrue(closed["topSafetyVisible"], closed)
                            self.assertEqual(closed["sidebar"]["position"], "sticky")

                            tools = page.locator("details.workspace-tools")
                            tools.locator("summary").click()
                            expect(tools).to_have_attribute("open", "")
                            page.get_by_role("navigation", name="Workspace tools").get_by_role(
                                "button", name="Career Stories", exact=True).click()
                            expect(page.get_by_role(
                                "heading", name="Career story bank", exact=True)).to_be_visible()
                            page.wait_for_timeout(150)
                            opened = page.evaluate(MEASURE)
                            self.assertEqual(opened["scrollY"], 0)
                            self.assertTrue(opened["toolsOpen"])
                            self.assertTrue(opened["sideNoteVisible"], opened)
                            self.assertTrue(opened["sideNoteStatusVisible"], opened)
                            self.assertEqual(
                                opened["sideNotePText"],
                                "Manual review only External submission OFF",
                            )
                            self.assertLessEqual(
                                opened["sidebarScrollHeight"],
                                opened["sidebarClientHeight"] + 1,
                            )
                            self.assertEqual(opened["navOverflow"], "auto")
                            self.assertEqual(opened["toolsOverflow"], "auto")

                            page.evaluate(
                                "window.scrollTo(0, Math.min(1400, document.documentElement.scrollHeight - innerHeight))")
                            page.wait_for_timeout(200)
                            scrolled = page.evaluate(MEASURE)
                            self.assertGreater(scrolled["scrollY"], 200)
                            self.assertFalse(scrolled["topSafetyVisible"])
                            self.assertTrue(scrolled["sideNoteVisible"], scrolled)
                            self.assertTrue(scrolled["sideNoteStatusVisible"], scrolled)
                            self.assertEqual(scrolled["sidebar"]["top"], 0)
                            self.assertEqual(scrolled["sidebar"]["bottom"], 900)
                            self.assertLessEqual(
                                scrolled["sideNote"]["right"], scrolled["sidebar"]["right"])

                            # Hidden items remain reachable through their own
                            # scrollable sidebar regions without losing safety.
                            page.locator(".sidebar > nav").get_by_role(
                                "button", name="Settings", exact=True).click()
                            expect(page.locator(".ai-settings-screen")).to_be_visible()
                            page.get_by_role("navigation", name="Workspace tools").get_by_role(
                                "button", name="Activity", exact=True).click()
                            expect(page.locator(".app-topbar h1")).to_have_text(
                                "See what is happening.")
                            page.wait_for_timeout(150)
                            after_nav = page.evaluate(MEASURE)
                            self.assertTrue(after_nav["sideNoteVisible"], after_nav)
                            self.assertTrue(after_nav["sideNoteStatusVisible"], after_nav)
                            self.assertEqual(
                                after_nav["sideNotePText"],
                                "Manual review only External submission OFF",
                            )
                            tools.locator("summary").click()
                            expect(tools).not_to_have_attribute("open", "")
                            closed_again = page.evaluate(MEASURE)
                            self.assertTrue(closed_again["sideNoteVisible"], closed_again)
                            self.assertTrue(closed_again["sideNoteStatusVisible"], closed_again)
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
            self.assertFalse(thread.is_alive(), "Isolated desktop shell API leaked")

    def test_first_and_last_scrollport_targets_keep_complete_outlines(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-desktop-focus-") as directory:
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
                        self.fail("Isolated desktop focus API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        targets = (
                            ("nav-first", "Dashboard", ".sidebar > nav", "button", False),
                            ("nav-last", "Diagnostics", ".sidebar > nav", "button", True),
                            ("tools-summary", "Workspace tools",
                             ".sidebar > .workspace-tools", "summary", False),
                            ("tools-first", "Pipeline",
                             ".sidebar > .workspace-tools", "button", False),
                            ("tools-last", "Activity",
                             ".sidebar > .workspace-tools", "button", True),
                        )
                        for scheme in ("light", "dark"):
                            context = browser.new_context(
                                viewport={"width": 1440, "height": 900},
                                color_scheme=scheme, reduced_motion="reduce",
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
                            tools = page.locator("details.workspace-tools")
                            if not tools.evaluate("el => el.open"):
                                tools.locator("summary").click()
                            page.get_by_role("navigation", name="Workspace tools").get_by_role(
                                "button", name="Career Stories", exact=True).click()
                            expect(page.get_by_role(
                                "heading", name="Career story bank", exact=True)).to_be_visible()
                            page.wait_for_timeout(200)
                            page.evaluate("window.scrollTo(0, 1300)")
                            page.wait_for_timeout(150)
                            # Establish keyboard focus-visible modality without
                            # leaving the page scroll at the top.
                            page.keyboard.press("Tab")
                            page.evaluate("window.scrollTo(0, 1300)")

                            for key, name, scope, tag, is_last in targets:
                                with self.subTest(scheme=scheme, target=name):
                                    page.evaluate("""([scope, isLast]) => {
                                      const el = document.querySelector(scope);
                                      el.scrollTop = isLast ? el.scrollHeight - el.clientHeight : 0;
                                    }""", [scope, is_last])
                                    if key == "tools-summary":
                                        locator = page.locator(f"{scope} > summary")
                                    else:
                                        locator = page.locator(scope).get_by_role(
                                            "button", name=name, exact=True)
                                    locator.focus()
                                    page.evaluate("window.scrollTo(0, 1300)")
                                    page.wait_for_timeout(100)
                                    state = page.evaluate(FOCUS_STATE)
                                    self.assertIn(name, state["text"])
                                    self.assertTrue(state["focusVisible"], state)
                                    self.assertEqual(state["scrollY"], 1300)
                                    self.assertEqual(
                                        state["safety"]["pText"],
                                        "Manual review only External submission OFF",
                                    )
                                    self.assertTrue(state["safety"]["pVisible"], state)
                                    self.assertTrue(state["safety"]["statusVisible"], state)
                                    self.assertGreaterEqual(state["outlineWidth"], 3)
                                    self.assertNotEqual(state["outlineStyle"], "none")
                                    self.assertEqual(state["outlineColor"], state["focusRgb"])
                                    self.assertLessEqual(
                                        state["outlineOffset"], -state["outlineWidth"], state)
                                    self.assertEqual(state["outlineRect"], state["elementRect"])
                                    self.assertIsNotNone(state["clip"])
                                    self.assertEqual(
                                        {edge: amount for edge, amount in state["clipped"].items()
                                         if amount > 0.5},
                                        {},
                                    )

                            # Enter on the last Workspace tools target still navigates.
                            page.keyboard.press("Enter")
                            expect(page.locator(".app-topbar h1")).to_have_text(
                                "See what is happening.")
                            page.wait_for_timeout(150)
                            after_enter = page.evaluate(FOCUS_STATE)
                            self.assertTrue(after_enter["safety"]["pVisible"], after_enter)
                            self.assertTrue(after_enter["safety"]["statusVisible"], after_enter)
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
            self.assertFalse(thread.is_alive(), "Isolated desktop focus API leaked")


if __name__ == "__main__":
    unittest.main()
