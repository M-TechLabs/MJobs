"""Focused headless regression for Jobs control validation ARIA and capture alert visibility."""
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


def _seed_audit_fixture(store: Store, root: Path) -> None:
    _seed(store)
    save_resume(
        store, root, 'fixture', 'morgan-example-base-resume.txt', 'text/plain',
        b'Synthetic fictional base resume for control validation.\n',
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


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class JobsControlValidationBrowserTests(unittest.TestCase):
    def _context(self, browser, origin, width, height, theme, external, page_errors, *,
                 wizard_hidden=True, route_guard=None):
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
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                return route.abort()
            if route_guard and route_guard(route, url):
                return None
            route.continue_()

        context.route('**/*', guard)
        page = context.new_page()
        page.set_default_timeout(8000)
        page.on('pageerror', lambda error: page_errors.append(str(error)))
        return context, page

    def _open_jobs(self, page, origin, width):
        page.goto(origin, wait_until='domcontentloaded')
        page.wait_for_function("() => document.querySelector('#active-profile')?.value === 'fixture'")
        page.wait_for_timeout(500)
        if width <= 780:
            page.locator('nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]').first.click()
        else:
            page.locator('nav[aria-label="Main navigation"] button[data-navigation-destination="Jobs"]').first.click()
        page.wait_for_selector('.job-card')
        page.wait_for_load_state('networkidle')
        page.wait_for_timeout(200)

    def test_filter_validation_associates_failing_control_and_503_adds_no_aria_invalid(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-control-validation-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'control.db').as_posix()}")
            _seed_audit_fixture(store, root)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
                             operation_mode='FIXTURE')
            server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False,
                                                   timeout_graceful_shutdown=2))
            thread = threading.Thread(target=run_owned_browser_server,
                                      args=(server,), kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail('Isolated Jobs control API did not start')
                time.sleep(0.02)
            external: list[str] = []
            page_errors: list[str] = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height, theme in (
                            (320, 800, 'light'), (390, 844, 'dark'), (1440, 900, 'light')):
                            with self.subTest(viewport=f'{width}x{height}', theme=theme):
                                failed_once = [False]

                                def route_guard(route, url, failed_once=failed_once):
                                    if (failed_once[0] and route.request.method == 'GET'
                                            and url.path == '/jobs'):
                                        failed_once[0] = False
                                        route.fulfill(
                                            status=503, content_type='application/json',
                                            body=json.dumps({'detail': 'Synthetic local load failure'}))
                                        return True
                                    return False

                                context, page = self._context(
                                    browser, origin, width, height, theme, external, page_errors,
                                    route_guard=route_guard)
                                try:
                                    self._open_jobs(page, origin, width)
                                    min_score = 'input[aria-label="Minimum match score (%)"]'
                                    if width <= 780:
                                        page.locator('.jobs-filters-trigger').click()
                                        dialog = page.get_by_role('dialog', name='Filters')
                                        group = dialog.locator('details.jobs-filter-sheet-group').nth(1)
                                        group.locator('summary').click()
                                        page.wait_for_timeout(150)
                                        score = dialog.locator(min_score)
                                    else:
                                        page.locator('.jobs-filters-trigger').click()
                                        page.wait_for_timeout(150)
                                        score = page.locator(min_score)
                                    with page.expect_response(
                                        lambda response: '/jobs?' in response.url
                                        and 'min_match_score=150' in response.url
                                    ) as rejected:
                                        score.fill('150')
                                    self.assertEqual(rejected.value.status, 422)
                                    alert = dialog.get_by_role('alert') if width <= 780 else page.locator('.jobs-filter-error')
                                    expect(alert).to_be_visible()
                                    alert_id = alert.get_attribute('id')
                                    self.assertTrue(alert_id)
                                    self.assertEqual(score.get_attribute('aria-invalid'), 'true')
                                    self.assertIn(alert_id, (score.get_attribute('aria-describedby') or '').split())
                                    self.assertTrue(score.evaluate('el => !el.checkValidity()'))
                                    self.assertIsNone(
                                        page.locator('.jobs-filters-shell').get_by_label(
                                            'Search jobs', exact=True).get_attribute('aria-invalid'))
                                    expect(page.locator('.jobs-screen .job-card')).to_have_count(6)

                                    with page.expect_response(
                                        lambda response: '/jobs?' in response.url
                                        and 'min_match_score=' not in response.url
                                        and response.status == 200
                                    ):
                                        score.fill('')
                                    expect(page.locator('.jobs-filter-error')).to_have_count(0)
                                    self.assertIsNone(score.get_attribute('aria-invalid'))
                                    self.assertIsNone(score.get_attribute('aria-describedby'))
                                    expect(page.locator('.jobs-screen .job-card')).to_have_count(6)
                                    if width <= 780:
                                        dialog.get_by_role('button', name='Show results', exact=True).click()

                                    failed_once[0] = True
                                    with page.expect_response(
                                        lambda response: '/jobs?' in response.url and response.status == 503
                                    ):
                                        page.locator('.jobs-filters-shell').get_by_label(
                                            'Search jobs', exact=True).fill('Synthetic')
                                    expect(page.locator('.jobs-screen .error-state')).to_be_visible()
                                    expect(page.locator('.jobs-filter-error')).to_have_count(0)
                                    aria_state = page.evaluate("""() => [...document.querySelectorAll(
                                      '.jobs-filters-shell input, .jobs-filters-shell select, .jobs-filters-shell textarea'
                                    )].map(el => {
                                      const describedby = el.getAttribute('aria-describedby') || '';
                                      return {invalid: el.getAttribute('aria-invalid'),
                                        describedby,
                                        targets: describedby.split(/\\s+/).filter(Boolean).map(
                                          id => {
                                            const target = document.getElementById(id);
                                            return target ? (target.className || target.tagName) : null;
                                          })};
                                    })""")
                                    self.assertTrue(all(item['invalid'] is None for item in aria_state), aria_state)
                                    self.assertTrue(all(all(target and 'jobs-filter-error' not in target
                                                            for target in item['targets'])
                                                        for item in aria_state), aria_state)
                                    with page.expect_response(
                                        lambda response: '/jobs?' in response.url and response.status == 200
                                    ):
                                        page.locator('.jobs-screen .error-state').get_by_role(
                                            'button', name='Retry jobs').click()
                                    expect(page.locator('.jobs-screen .error-state')).to_have_count(0)
                                    expect(page.locator('.jobs-screen .job-card')).to_have_count(6)
                                finally:
                                    context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), 'Isolated Jobs control API did not stop')
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])

    def test_manual_capture_alert_clears_bottom_nav_and_cancel_clears_it(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-capture-alert-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'capture.db').as_posix()}")
            _seed_audit_fixture(store, root)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
                             operation_mode='FIXTURE')
            server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False,
                                                   timeout_graceful_shutdown=2))
            thread = threading.Thread(target=run_owned_browser_server,
                                      args=(server,), kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail('Isolated capture-alert API did not start')
                time.sleep(0.02)
            external: list[str] = []
            page_errors: list[str] = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for width, height, theme, wizard_hidden in (
                            (390, 844, 'light', True), (390, 844, 'dark', True),
                            (320, 800, 'light', True), (1440, 900, 'light', True),
                            (390, 844, 'light', False)):
                            with self.subTest(viewport=f'{width}x{height}', theme=theme,
                                              wizard_hidden=wizard_hidden):
                                context, page = self._context(
                                    browser, origin, width, height, theme, external, page_errors,
                                    wizard_hidden=wizard_hidden)
                                try:
                                    self._open_jobs(page, origin, width)
                                    page.get_by_role('button', name='Capture a job', exact=True).first.click()
                                    form = page.get_by_role('form', name='Manual job capture')
                                    form.wait_for(state='visible')
                                    form.get_by_role('textbox', name='Job title', exact=True).fill(
                                        'Synthetic Audit Role')
                                    form.get_by_role('textbox', name='Company', exact=True).fill(
                                        'Synthetic Audit Co')
                                    form.get_by_label('Job description', exact=True).fill(
                                        'Synthetic manual capture audit validation check.')
                                    form.get_by_label('Job reference URL', exact=True).fill(
                                        'https://jobs.example.invalid/role/audit')
                                    form.get_by_label('Other source fields (JSON)', exact=False).fill(
                                        '["not-an-object"]')
                                    save = form.get_by_role('button', name='Save captured job', exact=True)
                                    save.scroll_into_view_if_needed()
                                    save.click()
                                    page.wait_for_timeout(450)
                                    metrics = page.evaluate("""() => {
                                      const alert = document.querySelector(
                                        'form[aria-label="Manual job capture"] .jobs-capture-error');
                                      const nav = document.querySelector('.mobile-bottom-nav');
                                      const ar = alert?.getBoundingClientRect();
                                      const nr = nav?.getBoundingClientRect();
                                      const hits = [];
                                      if (ar) for (const f of [0.25, 0.5, 0.75, 0.95]) {
                                        const y = ar.top + ar.height * f;
                                        const hit = document.elementFromPoint(ar.left + ar.width / 2, y);
                                        hits.push(hit ? (hit.closest('.jobs-capture-error') ? 'alert'
                                          : hit.closest('.mobile-bottom-nav') ? 'nav' : hit.tagName) : null);
                                      }
                                      return {
                                        alertRect: ar ? {top: ar.top, bottom: ar.bottom} : null,
                                        navTop: nr ? nr.top : null,
                                        overlapPx: ar && nr ? Math.max(0, ar.bottom - nr.top) : 0,
                                        innerHeight, hits,
                                      };
                                    }""")
                                    self.assertIsNotNone(metrics['alertRect'])
                                    self.assertGreaterEqual(metrics['alertRect']['top'], 0)
                                    self.assertLessEqual(metrics['alertRect']['bottom'], metrics['innerHeight'])
                                    if metrics['navTop'] is not None:
                                        self.assertEqual(metrics['overlapPx'], 0, metrics)
                                        self.assertLessEqual(metrics['alertRect']['bottom'], metrics['navTop'])
                                    self.assertEqual(metrics['hits'], ['alert', 'alert', 'alert', 'alert'], metrics)
                                    form.get_by_role('button', name='Cancel', exact=True).click()
                                    expect(form).to_have_count(0)
                                    expect(page.locator('.jobs-capture-error')).to_have_count(0)
                                    expect(page.locator('main > .alert')).to_have_count(0)
                                    expect(page.locator('.jobs-screen .job-card')).to_have_count(6)
                                finally:
                                    context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), 'Isolated capture-alert API did not stop')
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])


if __name__ == '__main__':
    unittest.main()
