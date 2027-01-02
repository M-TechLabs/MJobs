"""Focused headless regression for selected Jobs row keyboard focus (item 67).

Uses only a temporary fictional SQLite fixture and a loopback FastAPI server.
It reproduces opening a job row with Enter, returning with Enter on Back to
jobs, and verifying the restored selected row keeps a distinct keyboard-only
focus indicator in both themes and both viewport sizes, without a pointer or
blurred focus hint, while selected state, hover, click, and the external
submission OFF boundary remain intact.
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import func, select

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
VIEWPORTS = ((390, 844, "light"), (667, 375, "dark"),
             (390, 844, "dark"), (667, 375, "light"))
EXPECTED_WRITES = {
    ("POST", "/profiles/fixture/jobs/role1/view"),
    ("POST", "/profiles/fixture/jobs/role1/resume-alignment-preview"),
}

STATE_JS = """() => {
  const computedColor = name => {
    const probe = document.createElement('span');
    probe.style.display = 'none';
    probe.style.color = `var(${name})`;
    document.body.append(probe);
    const value = getComputedStyle(probe).color;
    probe.remove();
    return value;
  };
  const readElement = el => {
    if (!el) return null;
    const style = getComputedStyle(el);
    const rect = el.getBoundingClientRect();
    return {
      tag: el.tagName,
      jobId: el.dataset ? el.dataset.jobId || null : null,
      className: typeof el.className === 'string' ? el.className : '',
      text: (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120),
      focusVisible: el.matches(':focus-visible'),
      outlineStyle: style.outlineStyle,
      outlineWidth: parseFloat(style.outlineWidth) || 0,
      outlineOffset: parseFloat(style.outlineOffset) || 0,
      outlineColor: style.outlineColor,
      boxShadow: style.boxShadow,
      backgroundColor: style.backgroundColor,
      ariaCurrent: el.getAttribute('aria-current'),
      rect: {
        left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
        width: rect.width, height: rect.height,
      },
    };
  };
  const active = document.activeElement;
  const row = document.querySelector('button[data-job-id="role1"]');
  const wrapper = row ? row.parentElement : null;
  const header = document.querySelector('.app-topbar');
  const headerStyle = header ? getComputedStyle(header) : null;
  const headerBottom = header && headerStyle
    && (headerStyle.position === 'sticky' || headerStyle.position === 'fixed')
    ? header.getBoundingClientRect().bottom : 0;
  const bottom = document.querySelector('.mobile-bottom-nav');
  const bottomStyle = bottom ? getComputedStyle(bottom) : null;
  const bottomRect = bottom ? bottom.getBoundingClientRect() : null;
  const bottomNavTop = bottom && bottomStyle && bottomStyle.display !== 'none'
    && bottomRect.height > 0 ? bottomRect.top : innerHeight;
  const visibleBottom = row ? Math.min(
    row.getBoundingClientRect().bottom, innerHeight, bottomNavTop) : 0;
  const visibleTop = row ? row.getBoundingClientRect().top : 0;
  const probeY = (visibleTop + visibleBottom) / 2;
  const probeX = row
    ? row.getBoundingClientRect().left + row.getBoundingClientRect().width / 2 : 0;
  const hit = document.elementFromPoint(probeX, probeY);
  return {
    active: active && active !== document.body ? readElement(active) : null,
    bodyActive: !active || active === document.body,
    row: readElement(row),
    wrapper: readElement(wrapper),
    tokens: {
      focus: computedColor('--color-focus'),
      selection: computedColor('--color-selection'),
      hover: computedColor('--color-hover'),
      surface: computedColor('--color-surface'),
      accent: computedColor('--color-accent'),
    },
    headerBottom,
    bottomNavTop,
    visibleTop,
    visibleBottom,
    hitsVisibleRow: Boolean(hit && row && (hit === row || row.contains(hit))),
    innerWidth,
    innerHeight,
    scrollY,
    overflowX: document.documentElement.scrollWidth - innerWidth,
  };
}"""


def _seed(store: Store) -> None:
    store.migrate()
    store.bind_workspace_mode("FIXTURE")
    profile = deepcopy(PROFILE)
    profile["name"] = "Morgan Example"
    profile["email"] = "morgan@example.test"
    store.save_profile(profile)
    profile_version = store.profile("fixture")["version"]
    with store.engine.begin() as connection:
        connection.execute(m.companies.insert(), [
            {"id": "cedar", "name": "Cedar Labs", "domain": "cedar.example.test"},
            {"id": "brightline", "name": "Brightline Works",
             "domain": "brightline.example.test"},
        ])
        for job_id, company_id, title, score in (
            ("role1", "cedar", "Platform Engineer", 100),
            ("role2", "brightline", "Product Operations Lead", 91),
        ):
            connection.execute(m.jobs.insert(), {
                "id": job_id, "company_id": company_id,
                "requisition": f"REQ-{job_id}", "title": title,
                "description": "Synthetic role for focused browser checks.",
                "skills": ["Python"], "location": "Remote",
                "remote_type": "REMOTE",
                "attributes": {"status": "ACTIVE", "fictional": True},
            })
            connection.execute(m.routes.insert(), {
                "id": f"route-{job_id}", "job_id": job_id, "company_id": company_id,
                "provider": "mock-ats", "tenant": "synthetic",
                "requisition": f"REQ-{job_id}",
                "url": f"https://jobs.example.test/{job_id}",
            })
            connection.execute(m.matches.insert(), {
                "id": f"match-{job_id}", "job_id": job_id, "profile_id": "fixture",
                "profile_version": profile_version, "score": score,
                "missing": [], "components": {"skills": 80},
            })


def _rgb(color: str) -> tuple[int, int, int]:
    values = color[color.index("(") + 1:color.index(")")].split(",")
    return int(values[0]), int(values[1]), int(values[2])


def _luminance(color: str) -> float:
    channels = []
    for value in _rgb(color):
        channel = value / 255
        channels.append(channel / 12.92 if channel <= 0.04045 else
                        ((channel + 0.055) / 1.055) ** 2.4)
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(first: str, second: str) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class JobsSelectedRowFocus67BrowserTests(unittest.TestCase):
    def test_keyboard_focus_ring_restores_on_selected_row_without_pointer_hint(self):
        evidence_dir = os.environ.get("MJOBS_EVIDENCE_DIR")
        if evidence_dir:
            Path(evidence_dir).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="mjobs-selected-row-focus-67-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'focus.db').as_posix()}")
            _seed(store)
            with store.engine.connect() as connection:
                baseline = {
                    table.name: connection.execute(
                        select(func.count()).select_from(table)).scalar_one()
                    for table in (m.applications, m.documents, m.operations)
                }
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(uvicorn.Config(
                create_app(store, "http://127.0.0.1:1", root,
                           "redis://127.0.0.1:1/0", operation_mode="FIXTURE"),
                log_level="error", access_log=False, timeout_graceful_shutdown=2))
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            external: list[str] = []
            writes: list[tuple[str, str]] = []
            page_errors: list[str] = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail("Isolated selected-row focus API did not start")
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height, theme in VIEWPORTS:
                            with self.subTest(viewport=f"{width}x{height}", theme=theme):
                                self._run_case(
                                    browser, origin, width, height, theme,
                                    evidence_dir, external, writes, page_errors)
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                with store.engine.connect() as connection:
                    final = {
                        table.name: connection.execute(
                            select(func.count()).select_from(table)).scalar_one()
                        for table in (m.applications, m.documents, m.operations)
                    }
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), "Isolated selected-row focus API did not stop")
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])
            self.assertEqual(final, baseline)
            self.assertTrue(writes)
            self.assertEqual(set(writes) - EXPECTED_WRITES, set())

    def _run_case(self, browser, origin, width, height, theme, evidence_dir,
                  external, writes, page_errors):
        context = browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            reduced_motion="reduce",
            service_workers="block",
        )
        context.add_init_script(
            "localStorage.setItem('mjobs-profile','fixture');"
            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
            f"localStorage.setItem('mjobs-theme','{theme}');")

        def guard(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                return route.abort()
            if route.request.method not in {"GET", "HEAD", "OPTIONS"}:
                writes.append((route.request.method, url.path))
            route.continue_()

        context.route("**/*", guard)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        try:
            page.goto(origin, wait_until="domcontentloaded")
            page.wait_for_selector("main")
            page.locator(
                'nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]'
            ).first.click()
            row = page.locator('button[data-job-id="role1"]')
            expect(row).to_be_visible()
            self.assertTrue(page.locator(".persistent-safety").is_visible())
            safety_text = page.locator(".persistent-safety").inner_text()
            self.assertIn("Manual review only", safety_text)
            self.assertIn("External submission OFF", safety_text)

            # Keyboard-modality tab reach to the job row.
            page.locator(".skip-link").focus()
            reached = False
            for _ in range(120):
                page.keyboard.press("Tab")
                if page.evaluate(
                    "() => document.activeElement && document.activeElement.dataset.jobId"
                ) == "role1":
                    reached = True
                    break
            self.assertTrue(reached, "Keyboard Tab did not reach the role1 row")
            initial = page.evaluate(STATE_JS)
            self.assertEqual(initial["active"]["jobId"], "role1")
            self.assertTrue(initial["active"]["focusVisible"])
            self.assertEqual(initial["active"]["outlineStyle"], "solid")
            self.assertGreaterEqual(initial["active"]["outlineWidth"], 3)
            self.assertEqual(initial["active"]["outlineColor"], initial["tokens"]["focus"])
            self.assertNotIn("selected", initial["row"]["className"].split())
            self.assertIn("bulk-selectable-card", initial["wrapper"]["className"])
            self.assertNotIn("is-selected", initial["wrapper"]["className"].split())

            # Enter opens mobile detail; Back to jobs receives focus.
            page.keyboard.press("Enter")
            back = page.get_by_role("button", name="Back to jobs", exact=True)
            expect(back).to_be_focused()
            expect(page.locator(".jobs-workspace.is-mobile-detail")).to_have_count(1)

            # Enter on Back to jobs restores the row and its visible focus ring.
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => document.activeElement && document.activeElement.dataset.jobId === 'role1'"
            )
            page.wait_for_timeout(80)
            restored = page.evaluate(STATE_JS)
            self.assertEqual(restored["active"]["jobId"], "role1")
            self.assertTrue(restored["active"]["focusVisible"])
            self.assertIn("selected", restored["row"]["className"].split())
            self.assertEqual(restored["row"]["ariaCurrent"], "true")
            self.assertIn("is-selected", restored["wrapper"]["className"].split())
            self.assertEqual(restored["row"]["outlineStyle"], "solid")
            self.assertGreaterEqual(restored["row"]["outlineWidth"], 3)
            self.assertLessEqual(restored["row"]["outlineOffset"], 0)
            self.assertEqual(restored["row"]["outlineColor"], restored["tokens"]["focus"])
            self.assertNotEqual(restored["row"]["outlineColor"],
                                restored["wrapper"]["outlineColor"])
            self.assertGreaterEqual(
                _contrast(restored["row"]["outlineColor"], restored["tokens"]["selection"]),
                3.0)
            self.assertEqual(restored["wrapper"]["outlineStyle"], "solid")
            self.assertGreaterEqual(restored["wrapper"]["outlineWidth"], 1)
            self.assertEqual(restored["wrapper"]["outlineColor"],
                             restored["tokens"]["accent"])
            self.assertEqual(restored["wrapper"]["backgroundColor"],
                             restored["tokens"]["selection"])
            self.assertEqual(restored["row"]["boxShadow"], "none")
            self.assertLessEqual(restored["overflowX"], 0.5)
            row_rect = restored["row"]["rect"]
            self.assertGreater(row_rect["width"], 0)
            self.assertGreaterEqual(row_rect["left"], -0.5)
            self.assertLessEqual(row_rect["right"], restored["innerWidth"] + 0.5)
            self.assertGreaterEqual(row_rect["top"] + 0.5, restored["headerBottom"])
            self.assertGreater(restored["visibleBottom"] - restored["visibleTop"], 40)
            self.assertTrue(restored["hitsVisibleRow"])
            if evidence_dir:
                page.screenshot(path=str(
                    Path(evidence_dir) / f"restored-focused-{width}x{height}-{theme}.png"))

            # Blur removes the keyboard focus hint while preserving selected state.
            page.evaluate("() => document.activeElement && document.activeElement.blur()")
            page.wait_for_timeout(50)
            blurred = page.evaluate(STATE_JS)
            self.assertTrue(blurred["bodyActive"])
            self.assertIn("selected", blurred["row"]["className"].split())
            self.assertEqual(blurred["row"]["ariaCurrent"], "true")
            self.assertIn("is-selected", blurred["wrapper"]["className"].split())
            self.assertEqual(blurred["row"]["outlineStyle"], "none")
            self.assertEqual(blurred["row"]["outlineWidth"], 0)
            self.assertEqual(blurred["row"]["boxShadow"], "none")
            self.assertEqual(blurred["wrapper"]["outlineStyle"], "solid")
            self.assertEqual(blurred["wrapper"]["outlineWidth"], 1)
            self.assertEqual(blurred["wrapper"]["outlineColor"],
                             blurred["tokens"]["accent"])
            self.assertEqual(blurred["wrapper"]["backgroundColor"],
                             blurred["tokens"]["selection"])
            if evidence_dir:
                page.screenshot(path=str(
                    Path(evidence_dir) / f"selected-blurred-{width}x{height}-{theme}.png"))

            # Unselected row hover still uses the hover token.
            role2_wrapper = page.locator(
                'button[data-job-id="role2"]').locator("xpath=..")
            role2 = page.locator('button[data-job-id="role2"]')
            self.assertEqual(role2_wrapper.evaluate(
                "el => getComputedStyle(el).backgroundColor"), blurred["tokens"]["surface"])
            role2.hover()
            page.wait_for_timeout(60)
            self.assertEqual(role2_wrapper.evaluate(
                "el => getComputedStyle(el).backgroundColor"), blurred["tokens"]["hover"])

            # Pointer click still opens detail; pointer Back restores selection without a focus ring.
            row.click()
            back = page.get_by_role("button", name="Back to jobs", exact=True)
            expect(back).to_be_focused()
            back.click()
            page.wait_for_function(
                "() => document.activeElement && document.activeElement.dataset.jobId === 'role1'"
            )
            page.wait_for_timeout(80)
            pointer = page.evaluate(STATE_JS)
            self.assertEqual(pointer["active"]["jobId"], "role1")
            self.assertFalse(pointer["active"]["focusVisible"])
            self.assertIn("selected", pointer["row"]["className"].split())
            self.assertEqual(pointer["row"]["ariaCurrent"], "true")
            self.assertEqual(pointer["row"]["outlineStyle"], "none")
            self.assertEqual(pointer["row"]["outlineWidth"], 0)
            self.assertEqual(pointer["row"]["boxShadow"], "none")
            self.assertEqual(pointer["wrapper"]["outlineStyle"], "solid")
            self.assertEqual(pointer["wrapper"]["outlineWidth"], 1)
            self.assertEqual(pointer["wrapper"]["outlineColor"],
                             pointer["tokens"]["accent"])
            self.assertEqual(pointer["wrapper"]["backgroundColor"],
                             pointer["tokens"]["selection"])
            page.wait_for_load_state("networkidle")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
