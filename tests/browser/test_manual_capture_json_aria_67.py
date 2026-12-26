"""Focused headless regression for manual-capture JSON field error association."""
from __future__ import annotations
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import text
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from packages.persistence.store import Store
from tests.browser.test_pipeline_layout_67 import _seed

ROOT = Path(__file__).resolve().parents[2]
ALERT_ID = 'manual-capture-validation-error'


def _job_count(store: Store) -> int:
    with store.engine.connect() as connection:
        return connection.execute(text('SELECT count(*) FROM canonical_jobs')).scalar_one()


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class ManualCaptureJsonAriaBrowserTests(unittest.TestCase):
    def _run(self, *, json_value: str, route_guard_factory=None,
             after_open=None) -> None:
        with tempfile.TemporaryDirectory(prefix='mjobs-capture-json-aria-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'capture-aria.db').as_posix()}")
            _seed(store)
            baseline_jobs = _job_count(store)
            sock = bound_browser_socket()
            origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
                             operation_mode='FIXTURE')
            server = uvicorn.Server(uvicorn.Config(
                app, log_level='error', access_log=False, timeout_graceful_shutdown=2))
            thread = threading.Thread(
                target=run_owned_browser_server, args=(server,),
                kwargs={'sockets': [sock]}, daemon=True)
            external: list[str] = []
            page_errors: list[str] = []
            try:
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated manual-capture API did not start')
                    time.sleep(0.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = None
                    try:
                        context = browser.new_context(
                            viewport={'width': 390, 'height': 844},
                            device_scale_factor=1, reduced_motion='reduce',
                            service_workers='block', locale='en-US')
                        context.add_init_script(
                            "localStorage.setItem('mjobs-profile','fixture');"
                            "localStorage.setItem('mjobs-theme','light');"
                            "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');")
                        route_guard = (
                            route_guard_factory(origin, external)
                            if route_guard_factory else None
                        )

                        def guard(route):
                            url = urlsplit(route.request.url)
                            if url.netloc != urlsplit(origin).netloc:
                                external.append(route.request.url)
                                return route.abort()
                            if route.request.method == 'POST' and url.path == '/matches':
                                return route.fulfill(
                                    status=202, content_type='application/json',
                                    body=json.dumps({'operation_id': 'synthetic-capture-op'}))
                            if (route.request.method == 'GET'
                                    and url.path == '/operations/synthetic-capture-op'):
                                return route.fulfill(
                                    status=200, content_type='application/json',
                                    body=json.dumps({
                                        'id': 'synthetic-capture-op', 'kind': 'MATCHES',
                                        'entity_id': 'fixture', 'state': 'COMPLETED',
                                        'error': None, 'attempt_count': 1,
                                        'updated_at': '2026-12-26T00:00:00Z',
                                        'current_step': None, 'next_attempt_at': None,
                                        'params': {},
                                    }))
                            if route_guard and route_guard(route, url):
                                return None
                            route.continue_()

                        context.route('**/*', guard)
                        page = context.new_page()
                        page.set_default_timeout(8000)
                        page.on('pageerror', lambda error: page_errors.append(str(error)))
                        page.goto(origin, wait_until='domcontentloaded')
                        page.wait_for_function(
                            "() => document.querySelector('#active-profile')?.value === 'fixture'")
                        page.wait_for_timeout(500)
                        page.locator(
                            'nav.mobile-bottom-nav button[data-navigation-destination="Jobs"]'
                        ).first.click()
                        expect(page.locator('.job-card').first).to_be_visible()
                        page.get_by_role(
                            'button', name='Capture a job', exact=True).first.click()
                        form = page.get_by_role('form', name='Manual job capture')
                        expect(form).to_be_visible()
                        form.get_by_role('textbox', name='Job title', exact=True).fill(
                            'Synthetic Capture Aria Role')
                        form.get_by_role('textbox', name='Company', exact=True).fill(
                            'Synthetic Capture Aria Co')
                        form.get_by_label('Job description', exact=True).fill(
                            'Synthetic manual capture JSON aria validation check.')
                        form.get_by_label('Job reference URL', exact=True).fill(
                            'https://jobs.example.invalid/role/capture-aria')
                        textarea = form.get_by_label('Other source fields (JSON)', exact=False)
                        textarea.fill(json_value)
                        if after_open:
                            after_open(page, form, textarea, baseline_jobs, store)
                    finally:
                        if context is not None:
                            context.close()
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
            self.assertFalse(thread.is_alive(), 'Isolated manual-capture API did not stop')
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])

    def test_json_validation_error_associates_only_field_and_recovers_to_saved_result(self):
        def attempt(page, form, textarea, baseline_jobs, store):
            posts: list[tuple[str, str]] = []

            def on_request(request):
                if request.method != 'GET':
                    posts.append((request.method, urlsplit(request.url).path))

            page.on('request', on_request)
            save = form.get_by_role('button', name='Save captured job', exact=True)
            save.scroll_into_view_if_needed()
            save.click()
            alert = form.locator('.jobs-capture-error')
            expect(alert).to_be_visible()
            expect(alert).to_contain_text('Other source fields must be a JSON object.')
            self.assertEqual(alert.get_attribute('id'), ALERT_ID)
            self.assertEqual(textarea.get_attribute('aria-invalid'), 'true')
            self.assertEqual(textarea.get_attribute('aria-describedby'), ALERT_ID)
            self.assertEqual(page.locator('main > .alert').count(), 0)
            self.assertEqual(posts, [])
            self.assertEqual(_job_count(store), baseline_jobs)
            for label, expected in (
                ('Job title', 'Synthetic Capture Aria Role'),
                ('Company', 'Synthetic Capture Aria Co'),
                ('Job reference URL', 'https://jobs.example.invalid/role/capture-aria'),
                ('Other source fields (JSON)', '["not-an-object"]'),
            ):
                self.assertEqual(
                    form.get_by_label(label, exact=False).input_value(), expected)
            self.assertIn(
                'Save captured job',
                page.evaluate('() => document.activeElement?.textContent || ""'))

            textarea.fill('{"source":"corrected"}')
            expect(form.locator('.jobs-capture-error')).to_have_count(0)
            self.assertIsNone(textarea.get_attribute('aria-invalid'))
            self.assertIsNone(textarea.get_attribute('aria-describedby'))
            self.assertEqual(textarea.input_value(), '{"source":"corrected"}')
            self.assertEqual(
                form.get_by_label('Job title', exact=True).input_value(),
                'Synthetic Capture Aria Role')
            self.assertEqual(posts, [])

            save.scroll_into_view_if_needed()
            with page.expect_response(
                lambda response: (
                    response.url.endswith('/jobs/manual')
                    and response.request.method == 'POST')
            ) as captured:
                save.click()
            self.assertEqual(captured.value.status, 201)
            expect(form).to_have_count(0)
            expect(page.get_by_role('status').filter(
                has_text='Job captured and evaluated')).to_be_visible()
            self.assertEqual(
                [item for item in posts if item == ('POST', '/jobs/manual')],
                [('POST', '/jobs/manual')])
            self.assertEqual(_job_count(store), baseline_jobs + 1)
            page.wait_for_timeout(300)
            expect(page.locator('.job-detail').get_by_role(
                'heading', name='Synthetic Capture Aria Role', exact=True)).to_be_visible()
            page.reload(wait_until='domcontentloaded')
            expect(page.locator('.job-card').filter(
                has_text='Synthetic Capture Aria Role')).to_be_visible()
            self.assertEqual(_job_count(store), baseline_jobs + 1)

        self._run(json_value='["not-an-object"]', after_open=attempt)

    def test_server_same_string_and_503_errors_never_mark_json_field_invalid(self):
        def route_guard_factory(origin, external):
            plan = ['same_string_422', '503']

            def guard(route, url):
                if route.request.method != 'POST' or url.path != '/jobs/manual':
                    return False
                if not plan:
                    return False
                kind = plan.pop(0)
                if kind == 'same_string_422':
                    route.fulfill(
                        status=422, content_type='application/json',
                        body=json.dumps({'detail': 'Other source fields must be a JSON object.'}))
                else:
                    route.fulfill(
                        status=503, content_type='application/json',
                        body=json.dumps({'detail': 'Synthetic capture service unavailable'}))
                return True

            return guard

        def attempt(page, form, textarea, baseline_jobs, store):
            posts: list[tuple[str, str]] = []
            failed_statuses: list[int] = []

            def on_response(response):
                url = urlsplit(response.url)
                if url.path == '/jobs/manual' and response.request.method == 'POST':
                    posts.append((response.request.method, url.path))
                    failed_statuses.append(response.status)

            page.on('response', on_response)
            save = form.get_by_role('button', name='Save captured job', exact=True)
            alert = form.locator('.jobs-capture-error')
            for status, message in (
                (422, 'Other source fields must be a JSON object.'),
                (503, 'Synthetic capture service unavailable'),
            ):
                save.scroll_into_view_if_needed()
                with page.expect_response(
                    lambda response, expected=status: (
                        response.url.endswith('/jobs/manual')
                        and response.request.method == 'POST'
                        and response.status == expected)
                ):
                    save.click()
                expect(alert).to_be_visible()
                expect(alert).to_contain_text(message)
                self.assertIsNone(textarea.get_attribute('aria-invalid'))
                self.assertIsNone(textarea.get_attribute('aria-describedby'))
                self.assertEqual(textarea.input_value(), '{}')
                self.assertEqual(
                    form.get_by_label('Job title', exact=True).input_value(),
                    'Synthetic Capture Aria Role')
                self.assertEqual(_job_count(store), baseline_jobs)

            save.scroll_into_view_if_needed()
            with page.expect_response(
                lambda response: (
                    response.url.endswith('/jobs/manual')
                    and response.request.method == 'POST'
                    and response.status == 201)
            ) as captured:
                save.click()
            self.assertEqual(captured.value.status, 201)
            expect(form).to_have_count(0)
            expect(page.get_by_role('status').filter(
                has_text='Job captured and evaluated')).to_be_visible()
            self.assertEqual(failed_statuses, [422, 503, 201])
            self.assertEqual(posts, [('POST', '/jobs/manual')] * 3)
            self.assertEqual(_job_count(store), baseline_jobs + 1)

        self._run(json_value='{}', route_guard_factory=route_guard_factory,
                  after_open=attempt)


if __name__ == '__main__':
    unittest.main()
