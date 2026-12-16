"""Connected, synthetic browser proof for the read-only resume alignment preview."""
from pathlib import Path
import json
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from sqlalchemy import update
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.test_spine import PROFILE


class ResumeAlignmentPreviewBrowserTests(unittest.TestCase):
    def test_preview_shows_exact_support_and_unmatched_terms_before_explicit_prepare(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'alignment.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('FIXTURE')
            store.save_profile(dict(PROFILE, facts=[
                dict(PROFILE['facts'][0], id='python', text='Python'),
                dict(PROFILE['facts'][0], id='duty', kind='responsibility',
                     text='Administer Linux servers and restore production services.'),
                dict(PROFILE['facts'][1], id='pending-kubernetes', text='Kubernetes', user_approved=False),
            ]))
            with fixture_server() as fixture:
                from services.discovery.pipeline import discover
                discover(store, fixture, 'fixture')
            job = store.jobs()[0]
            with store.engine.begin() as connection:
                connection.execute(update(m.jobs).where(m.jobs.c.id == job['id']).values(
                    skills=['Python', 'Kubernetes'],
                    description=('Responsibilities:\n- Administer Linux servers and restore production services.\n'
                                 '- Coordinate cross-team incident communication and status updates.\n'
                                 'Requirements:\n')))

            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            app = create_app(store, 'http://127.0.0.1:1', root,
                'redis://127.0.0.1:1/0', operation_mode='FIXTURE')
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Resume-alignment API did not start')
                    time.sleep(.02)
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    context = browser.new_context()
                    external = []
                    prepare_requests = []

                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()

                    context.route('**/*', local_only)
                    page = context.new_page()
                    page.on('request', lambda request: prepare_requests.append(request.post_data_json)
                            if request.url == origin + '/applications' and request.method == 'POST' else None)

                    def complete_prepare_readback(route):
                        operation_id = route.request.url.rsplit('/', 1)[-1]
                        route.fulfill(status=200, content_type='application/json', body=json.dumps({
                            'id':operation_id,'kind':'PREPARE','state':'COMPLETED','error':None,
                            'attempt_count':0,'cancel_requested':False,'updated_at':'2026-10-08T00:00:00Z'}))

                    page.route('**/operations/*', complete_prepare_readback)
                    page.goto(origin)
                    page.evaluate("localStorage.setItem('mjobs-profile','fixture')")
                    page.reload()
                    page.set_default_timeout(5000)
                    page.evaluate('window.__resumePreviewRouteCapture = { stale: false, current: false }')
                    expect(page.locator('.job-grid .job-list .job-card').first).to_be_visible()
                    before = (store.count('applications'), store.count('documents'), store.count('worker_operations'))
                    page.locator('.job-grid .job-list .job-card').first.click()
                    page.get_by_label('Order approved skills for this job', exact=True).check()
                    preview_button = page.get_by_role('button', name='Preview keyword alignment', exact=True)
                    expect(preview_button).to_be_visible()
                    prepare_button = page.get_by_role('button', name="Prepare Application", exact=True)
                    preview = page.get_by_role('region', name='Resume keyword alignment preview')
                    expect(preview).to_contain_text('All eligible approved facts are in the default resume selection.')
                    expect(prepare_button).to_be_enabled()
                    self.assertEqual(prepare_requests, [])
                    self.assertEqual((store.count('applications'), store.count('documents'), store.count('worker_operations')), before)
                    page.get_by_label('Choose resume facts', exact=True).check()
                    expect(preview).to_contain_text('Read-only preview for this saved job and profile version.')
                    expect(preview).to_contain_text('Selected resume facts only.')
                    expect(preview.get_by_text('Python', exact=True)).to_be_visible()
                    expect(preview).to_contain_text('fact references: python')
                    expect(preview.get_by_text('Kubernetes', exact=True)).to_be_visible()
                    expect(preview.get_by_text('Unmatched skills: Kubernetes')).to_be_visible()
                    expect(preview.get_by_text('Unmatched responsibilities:', exact=False)).to_be_visible()
                    expect(preview).to_contain_text('fact references: duty')
                    expect(prepare_button).to_be_enabled()
                    self.assertEqual(prepare_requests, [])
                    self.assertEqual((store.count('applications'), store.count('documents'), store.count('worker_operations')), before)
                    # Reject a completed response for the previous selection before
                    # allowing the current selection response to complete.
                    held_stale = []
                    preview_pattern = '**/resume-alignment-preview'
                    def hold_stale_preview(route):
                        body = route.request.post_data_json or {}
                        if route.request.method == 'POST' and set(body.get('selected_fact_ids') or []) == {'python', 'duty'}:
                            held_stale.append(route)
                            page.unroute(preview_pattern, hold_stale_preview)
                            page.evaluate('kind => { window.__resumePreviewRouteCapture[kind] = true }', 'stale')
                        else:
                            route.continue_()
                    page.route(preview_pattern, hold_stale_preview)
                    with page.expect_request(lambda request:
                            request.url.endswith('/resume-alignment-preview') and request.method == 'POST' and
                            set((request.post_data_json or {}).get('selected_fact_ids') or []) == {'python', 'duty'}):
                        preview_button.click()
                    # Request events can precede route callback bookkeeping; await the capture marker.
                    page.wait_for_function('() => window.__resumePreviewRouteCapture.stale === true', timeout=5000)
                    self.assertEqual(len(held_stale), 1)

                    held_current = []
                    def hold_current_preview(route):
                        body = route.request.post_data_json or {}
                        if route.request.method == 'POST' and set(body.get('selected_fact_ids') or []) == {'duty'}:
                            held_current.append(route)
                            page.unroute(preview_pattern, hold_current_preview)
                            page.evaluate('kind => { window.__resumePreviewRouteCapture[kind] = true }', 'current')
                        else:
                            route.continue_()
                    page.route(preview_pattern, hold_current_preview)
                    with page.expect_request(lambda request:
                            request.url.endswith('/resume-alignment-preview') and request.method == 'POST' and
                            set((request.post_data_json or {}).get('selected_fact_ids') or []) == {'duty'}):
                        page.get_by_label('Include Python', exact=True).uncheck()
                    page.wait_for_function('() => window.__resumePreviewRouteCapture.current === true', timeout=5000)
                    self.assertEqual(len(held_current), 1)

                    stale_response = held_stale[0].fetch()
                    self.assertEqual(stale_response.status, 200)
                    with page.expect_request_finished(lambda request:
                            request.url.endswith('/resume-alignment-preview') and request.method == 'POST' and
                            set((request.post_data_json or {}).get('selected_fact_ids') or []) == {'python', 'duty'},
                            timeout=5000):
                        held_stale[0].fulfill(response=stale_response)
                    expect(page.get_by_role('button', name='Checking alignment…', exact=True)).to_be_visible()
                    expect(prepare_button).to_be_disabled()
                    expect(preview).not_to_contain_text('fact references: python')
                    self.assertEqual(prepare_requests, [])
                    self.assertEqual((store.count('applications'), store.count('documents'), store.count('worker_operations')), before)

                    current_response = held_current[0].fetch()
                    held_current[0].fulfill(response=current_response)
                    expect(preview).to_contain_text('Selected resume facts only.')
                    expect(preview).to_contain_text('Unmatched skills: Python; Kubernetes')
                    expect(preview).not_to_contain_text('fact references: python')
                    expect(preview).to_contain_text('fact references: duty')
                    expect(prepare_button).to_be_enabled()
                    self.assertEqual(prepare_requests, [])
                    self.assertEqual((store.count('applications'), store.count('documents'), store.count('worker_operations')), before)
                    page.get_by_label('Include Python', exact=True).check()
                    expect(preview).to_contain_text('supported by approved fact references: python')
                    expect(prepare_button).to_be_enabled()
                    self.assertEqual(prepare_requests, [])
                    self.assertEqual((store.count('applications'), store.count('documents'), store.count('worker_operations')), before)
                    refreshed_preview_url = origin + '/profiles/fixture/jobs/' + job['id'] + '/resume-alignment-preview'
                    with page.expect_response(lambda response: response.url == refreshed_preview_url and
                                              response.request.method == 'POST') as refreshed_preview:
                        page.get_by_role('button', name='Reload approved facts', exact=True).click()
                    self.assertEqual(refreshed_preview.value.status, 200)
                    self.assertTrue(refreshed_preview.value.json()['read_only'])
                    expect(page.get_by_text('Read-only preview for this saved job and profile version.', exact=False)).to_be_visible()
                    expect(prepare_button).to_be_enabled()
                    self.assertEqual(prepare_requests, [])
                    self.assertEqual((store.count('applications'), store.count('documents'), store.count('worker_operations')), before)

                    with page.expect_response(lambda response:response.url==origin+'/applications' and
                                              response.request.method=='POST') as queued_prepare:
                        prepare_button.click()
                    self.assertEqual(len(prepare_requests), 1)
                    payload = prepare_requests[0]
                    self.assertTrue(payload['expected_profile_version'])
                    self.assertTrue(payload['expected_job_fingerprint'])
                    self.assertCountEqual(payload['tailor_fact_ids'], ['python','duty'])
                    operation_id = queued_prepare.value.json()['operation_id']
                    with store.engine.connect() as connection:
                        operation = connection.execute(
                            m.operations.select().where(m.operations.c.id == operation_id)).mappings().one()
                    self.assertEqual(operation['kind'], 'PREPARE')
                    # The API persists the submitted list as sent; the selection is
                    # order-insensitive (the fingerprint is computed in profile order),
                    # so assert exact persisted order against the payload and exact membership.
                    self.assertEqual(operation['params']['tailor_fact_ids'], payload['tailor_fact_ids'])
                    self.assertCountEqual(operation['params']['tailor_fact_ids'], ['python','duty'])
                    self.assertEqual(operation['params']['job_id'], job['id'])
                    self.assertEqual(operation['params']['profile_version'], payload['expected_profile_version'])
                    self.assertEqual(store.count('worker_operations'), before[2] + 1)
                    self.assertEqual(store.count('documents'), before[1])
                    self.assertFalse(external)
                    context.close()
                    browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive())


if __name__ == '__main__':
    unittest.main()
