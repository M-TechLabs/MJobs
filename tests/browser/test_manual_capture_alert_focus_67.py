"""Focused regression for capture alert flow layout and keyboard focus reachability."""
from __future__ import annotations
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.documents.uploads import save_resume
from tests.browser.test_pipeline_layout_67 import _seed

ROOT = Path(__file__).resolve().parents[2]


def _seed_fixture(store: Store, root: Path) -> None:
    _seed(store)
    save_resume(
        store, root, 'fixture', 'morgan-example-base-resume.txt', 'text/plain',
        b'Synthetic fictional base resume for capture alert focus.\n',
        label='Platform resume', document_kind='BASE_RESUME',
    )
    with store.engine.begin() as connection:
        for source_id, provider, name in (
            ('fixture-source-cedar', 'greenhouse', 'Cedar Labs Careers'),
            ('fixture-source-brightline', 'lever', 'Brightline Works Board'),
        ):
            connection.execute(m.job_sources.insert().values(
                id=source_id, provider=provider, tenant='fixture', name=name,
                enabled=True, strategy='API', capabilities={}, poll_interval=3600,
                concurrency=1, request_timeout=5, rate_limit=30, jitter_seconds=0,
                health_status='HEALTHY', jobs_seen=2,
            ))
        connection.execute(m.company_sources.insert(), [
            {'id': 'fixture-company-source-cedar', 'company_id': 'cedar',
             'provider': 'greenhouse', 'tenant': 'fixture',
             'endpoint': 'https://boards.example.test/cedar',
             'discovered_automatically': False, 'collector_source_id': 'fixture-source-cedar'},
            {'id': 'fixture-company-source-brightline', 'company_id': 'brightline',
             'provider': 'lever', 'tenant': 'fixture',
             'endpoint': 'https://boards.example.test/brightline',
             'discovered_automatically': False, 'collector_source_id': 'fixture-source-brightline'},
        ])


METRICS_JS = """() => {
  const form = document.querySelector('form[aria-label="Manual job capture"]');
  const el = document.activeElement;
  if (!el || el.tagName === 'BODY' || !form) return { tag: 'BODY', inForm: false };
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  const outlineWidth = cs.outlineStyle === 'none' ? 0 : parseFloat(cs.outlineWidth) || 0;
  const outlineOffset = cs.outlineStyle === 'none' ? 0 : Math.abs(parseFloat(cs.outlineOffset) || 0);
  const ringPad = outlineWidth + outlineOffset;
  const ring = { top: r.top - ringPad, bottom: r.bottom + ringPad, left: r.left - ringPad, right: r.right + ringPad };
  const alert = form.querySelector('.jobs-capture-error');
  const actions = form.querySelector('.jobs-capture-actions');
  const topbar = document.querySelector('.app-topbar');
  const nav = document.querySelector('.mobile-bottom-nav');
  const ar = alert?.getBoundingClientRect();
  const tr = topbar?.getBoundingClientRect();
  const nr = nav?.getBoundingClientRect();
  const navVisible = !!nr && nr.height > 0 && getComputedStyle(nav).display !== 'none';
  const overlap = (a, b) => !a || !b ? 0 : Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
  const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  const label = el.getAttribute('aria-label')
    || el.closest('label')?.childNodes[0]?.textContent?.trim()
    || el.textContent.trim().slice(0, 30);
  return {
    tag: el.tagName, label, inForm: form.contains(el), scrollY: Math.round(scrollY),
    rect: { top: r.top, bottom: r.bottom, left: r.left, right: r.right },
    ring: { top: ring.top, bottom: ring.bottom, left: ring.left, right: ring.right },
    ringPad,
    hit: hit ? (el === hit || el.contains(hit) ? 'self'
      : hit.closest('.jobs-capture-error') ? 'alert'
      : hit.closest('.mobile-bottom-nav') ? 'nav'
      : hit.closest('.app-topbar') ? 'topbar' : hit.tagName) : null,
    rectInViewport: r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth,
    ringInViewport: ring.top >= 0 && ring.bottom <= innerHeight && ring.left >= 0 && ring.right <= innerWidth,
    rectOverlapAlert: overlap(r, ar), ringOverlapAlert: overlap(ring, ar),
    rectOverlapTopbar: overlap(r, tr), ringOverlapTopbar: overlap(ring, tr),
    navVisible, rectOverlapNav: navVisible ? overlap(r, nr) : 0,
    ringOverlapNav: navVisible ? overlap(ring, nr) : 0,
    alertRect: ar ? { top: ar.top, bottom: ar.bottom, left: ar.left, right: ar.right } : null,
    actionsTop: actions ? actions.getBoundingClientRect().top : null,
    topbarBottom: tr ? tr.bottom : null,
    navTop: navVisible ? nr.top : null,
    innerHeight, innerWidth,
  };
}"""


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class ManualCaptureAlertFocusBrowserTests(unittest.TestCase):
    def test_capture_alert_stays_in_flow_and_keyboard_focus_is_clear_at_both_directions(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-capture-alert-focus-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'alert-focus.db').as_posix()}")
            _seed_fixture(store, root)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
                             operation_mode='FIXTURE')
            server = uvicorn.Server(uvicorn.Config(
                app, log_level='error', access_log=False, timeout_graceful_shutdown=2))
            thread = threading.Thread(target=run_owned_browser_server, args=(server,),
                                      kwargs={'sockets': [sock]}, daemon=True)
            external: list[str] = []
            page_errors: list[str] = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated capture alert focus API did not start')
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        scenarios = (
                            (320, 800, 'light', True),
                            (320, 800, 'light', False),
                            (390, 844, 'light', True),
                            (390, 844, 'light', False),
                            (1440, 900, 'light', True),
                        )
                        for width, height, theme, wizard_hidden in scenarios:
                            with self.subTest(viewport=f'{width}x{height}', theme=theme,
                                              wizard_hidden=wizard_hidden):
                                self._run_scenario(
                                    browser, origin, width, height, theme, wizard_hidden,
                                    external, page_errors)
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), 'Isolated capture alert focus API did not stop')
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])

    def _run_scenario(self, browser, origin, width, height, theme, wizard_hidden,
                      external, page_errors):
        context = browser.new_context(
            viewport={'width': width, 'height': height}, device_scale_factor=1,
            reduced_motion='reduce', service_workers='block', locale='en-US')
        init = (
            "localStorage.setItem('mjobs-profile','fixture');"
            f"localStorage.setItem('mjobs-theme','{theme}');"
        )
        if wizard_hidden:
            init += "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
        context.add_init_script(init)

        def guard(route):
            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                return route.abort()
            route.continue_()

        context.route('**/*', guard)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on('pageerror', lambda error: page_errors.append(str(error)))
        try:
            page.goto(origin, wait_until='domcontentloaded')
            page.wait_for_function("() => document.querySelector('#active-profile')?.value === 'fixture'")
            page.wait_for_timeout(500)
            if width <= 780:
                page.locator(
                    'nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]'
                ).first.click()
            else:
                page.locator(
                    'nav[aria-label="Main navigation"] button[data-navigation-destination="Jobs"]'
                ).first.click()
            page.wait_for_selector('.job-card')
            page.wait_for_load_state('networkidle')
            page.wait_for_timeout(200)
            page.get_by_role('button', name='Capture a job', exact=True).first.click()
            form = page.get_by_role('form', name='Manual job capture')
            expect(form).to_be_visible()
            form.get_by_role('textbox', name='Job title', exact=True).fill(
                'Synthetic Capture Focus Role')
            form.get_by_role('textbox', name='Company', exact=True).fill(
                'Synthetic Capture Focus Co')
            form.get_by_label('Job description', exact=True).fill(
                'Synthetic manual capture alert focus validation check.')
            form.get_by_label('Job reference URL', exact=True).fill(
                'https://jobs.example.invalid/role/capture-focus')
            form.get_by_label('Other source fields (JSON)', exact=False).fill(
                '["not-an-object"]')
            save = form.get_by_role('button', name='Save captured job', exact=True)
            save.scroll_into_view_if_needed()
            save.click()
            alert = form.locator('.jobs-capture-error')
            expect(alert).to_be_visible()
            expect(alert).to_contain_text('Other source fields must be a JSON object.')
            self.assertEqual(alert.get_attribute('role'), 'alert')
            alert_info = page.evaluate("""() => {
              const a=document.querySelector('form[aria-label="Manual job capture"] .jobs-capture-error');
              const n=document.querySelector('.mobile-bottom-nav');
              const t=document.querySelector('.app-topbar');
              const actions=document.querySelector('form[aria-label="Manual job capture"] .jobs-capture-actions');
              const ar=a?.getBoundingClientRect(), nr=n?.getBoundingClientRect(), tr=t?.getBoundingClientRect();
              const navVisible=!!nr && nr.height>0 && getComputedStyle(n).display!=='none';
              const hit=ar?document.elementFromPoint(ar.left+ar.width/2, ar.top+ar.height/2):null;
              return { rect: ar?{top:ar.top,bottom:ar.bottom,left:ar.left,right:ar.right}:null,
                navVisible, navTop:navVisible?nr.top:null, topbarBottom:tr?tr.bottom:null,
                actionsTop:actions?actions.getBoundingClientRect().top:null,
                alertBeforeActions: actions ? a.compareDocumentPosition(actions) & Node.DOCUMENT_POSITION_FOLLOWING : false,
                centerHit: hit ? (hit.closest('.jobs-capture-error')?'alert':hit.tagName) : null };
            }""")
            self.assertIsNotNone(alert_info['rect'], alert_info)
            self.assertGreater(alert_info['rect']['left'], 0, alert_info)
            self.assertLess(alert_info['rect']['right'], width, alert_info)
            self.assertGreaterEqual(alert_info['rect']['top'], 0, alert_info)
            self.assertLessEqual(alert_info['rect']['bottom'], height, alert_info)
            if alert_info['topbarBottom'] is not None:
                self.assertGreaterEqual(alert_info['rect']['top'], alert_info['topbarBottom'], alert_info)
            if alert_info['navVisible']:
                self.assertLessEqual(alert_info['rect']['bottom'], alert_info['navTop'], alert_info)
            self.assertLessEqual(alert_info['rect']['bottom'], alert_info['actionsTop'], alert_info)
            self.assertTrue(alert_info['alertBeforeActions'], alert_info)
            self.assertEqual(alert_info['centerHit'], 'alert', alert_info)

            metrics = []

            def check_focus() -> dict:
                info = page.evaluate(METRICS_JS)
                self.assertTrue(info.get('inForm'), info)
                self.assertEqual(info['hit'], 'self', info)
                self.assertTrue(info['rectInViewport'], info)
                self.assertTrue(info['ringInViewport'], info)
                for key in ('rectOverlapAlert', 'ringOverlapAlert',
                            'rectOverlapTopbar', 'ringOverlapTopbar'):
                    self.assertEqual(info[key], 0, info)
                if info['navVisible']:
                    self.assertEqual(info['rectOverlapNav'], 0, info)
                    self.assertEqual(info['ringOverlapNav'], 0, info)
                metrics.append(info)
                return info

            initial = check_focus()
            self.assertIn('Save captured job', initial['label'], initial)

            backward = []
            for _ in range(20):
                page.keyboard.press('Shift+Tab')
                page.wait_for_timeout(90)
                info = page.evaluate(METRICS_JS)
                if not info.get('inForm'):
                    break
                backward.append(check_focus())
            self.assertEqual(
                {info['label'] for info in backward},
                {'Job title', 'Company', 'Job description', 'Location',
                 'Work arrangement', 'Job reference URL',
                 'Application URL', 'Reported discovery origin',
                 'Other source fields (JSON)'},
                backward,
            )

            forward = []
            entered = False
            for _ in range(30):
                page.keyboard.press('Tab')
                page.wait_for_timeout(90)
                info = page.evaluate(METRICS_JS)
                if info.get('inForm'):
                    entered = True
                    forward.append(check_focus())
                elif entered:
                    break
            self.assertEqual(
                {info['label'] for info in forward},
                {'Job title', 'Company', 'Job description', 'Location',
                 'Work arrangement', 'Job reference URL',
                 'Application URL', 'Reported discovery origin',
                 'Other source fields (JSON)', 'Save captured job', 'Cancel'},
                forward,
            )
            self.assertTrue(any(info['scrollY'] != initial['scrollY'] for info in backward + forward))

            form.get_by_role('button', name='Cancel', exact=True).click()
            expect(form).to_have_count(0)
            expect(page.locator('.jobs-capture-error')).to_have_count(0)
            expect(page.locator('main > .alert')).to_have_count(0)
            expect(page.locator('.jobs-screen .job-card')).to_have_count(6)
        finally:
            context.close()


if __name__ == '__main__':
    unittest.main()
