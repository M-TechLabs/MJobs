"""Actual browser/API source controls in isolated synthetic PERSONAL data."""
import copy
import os
from pathlib import Path
from fixtures.browser_ports import bound_browser_socket
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, expect
from sqlalchemy import select
import uvicorn

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from services.company_discovery.sources import list_company_source_view, upsert_company_job_source
from services.discovery.company_feed import import_company_feed_jobs
from tests.integration.test_employer_discovery_provenance import persist_aggregator_origin_fixture
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless((ROOT / 'apps/web/dist/index.html').is_file(), 'Build apps/web before browser acceptance')
class CompanySourceBrowserTests(unittest.TestCase):
    def test_personal_source_controls_persist_and_feedback_layout_remains_usable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'browser.db').as_posix()}")
            store.migrate()
            store.bind_workspace_mode('PERSONAL')
            store.save_profile(copy.deepcopy(PROFILE))
            other_profile = copy.deepcopy(PROFILE)
            other_profile['id'] = 'other-fixture'
            store.save_profile(other_profile)
            with store.engine.begin() as c:
                upsert(c, m.companies, {'id':'browser-fixture', 'name':'Browser Fixture Employer', 'domain':''})
            source = upsert_company_job_source(store, company_id='browser-fixture', provider='rss',
                tenant_identifier='browser-fixture', career_url='https://fixture.example/careers',
                feed_url='https://fixture.example/jobs.xml', collection_strategy='RSS',
                confidence=0.65, discovered_automatically=True)
            imported = import_company_feed_jobs(store, company_id='browser-fixture', source_id=source['id'],
                provider='rss', tenant='browser-fixture', endpoint=source['feed_url'], strategy='RSS',
                items=[{'guid':'one','title':'Python Engineer','description':'Python','link':'/careers/one'},
                       {'guid':'two','title':'SQL Analyst','description':'SQL','link':'/careers/two'}], profile_id='fixture')
            self.assertEqual(imported, 2)
            fixture_projection = next(row for row in list_company_source_view(store, 'fixture')
                                      if row['id'] == source['id'])
            self.assertEqual(fixture_projection['jobs_found'], 2)
            self.assertEqual(fixture_projection['relevant_jobs'], 2)
            origin_fixture = persist_aggregator_origin_fixture(store)
            app = create_app(store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0', operation_mode='PERSONAL')
            sock = bound_browser_socket()
            origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
            server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
            thread = threading.Thread(target=server.run, kwargs={'sockets':[sock]}, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            try:
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated browser API did not start')
                    time.sleep(0.02)
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True)
                    context = browser.new_context(viewport={'width':1365,'height':1000})
                    external = []
                    def local_only(route):
                        if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                            external.append(route.request.url)
                            route.abort()
                        else:
                            route.continue_()
                    context.route('**/*', local_only)
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(origin, wait_until='domcontentloaded')
                    page.locator('#active-profile').select_option('fixture')
                    page.get_by_role('button', name='Sources', exact=True).click()
                    card = page.locator(f'[data-source-id="{source["id"]}"]')
                    expect(card).to_be_visible()
                    card.get_by_text('Source details and fields', exact=True).click()
                    expect(card.locator('.company-source-facts')).to_be_visible()
                    required_fields = {
                        'Company': 'Browser Fixture Employer',
                        # These are the mounted labels for authored Official Domain and Careers URL.
                        'Domain': 'Not verified',
                        'Career Site': 'https://fixture.example/careers',
                        'ATS': 'rss / browser-fixture',
                        'Source Type': 'RSS · AUTO_DISCOVERED',
                        'Confidence': '65%',
                        # The mounted label is Source Priority in the authored field list.
                        'Source Priority': 'NORMAL',
                        'Status': 'COMPANY_SOURCE_REVIEW_REQUIRED',
                        'Jobs Found': '2',
                        # Bind the rendered count to the current profile-scoped persisted projection.
                        'Relevant Jobs': str(fixture_projection['relevant_jobs']),
                        'Last Checked': 'Not yet',
                        'Next Check': 'Not scheduled',
                    }
                    facts = card.locator('.company-source-facts > div')
                    rendered_fields = {}
                    for index in range(facts.count()):
                        fact = facts.nth(index)
                        rendered_fields[fact.locator('dt').inner_text()] = fact.locator('dd').inner_text()
                    for label, expected_value in required_fields.items():
                        self.assertEqual(rendered_fields.get(label), expected_value,
                                         f'Mounted source field {label!r} must show its fixture-backed value')
                    expect(card).to_contain_text('Not verified')
                    expect(card).to_contain_text('Not scheduled')
                    card.get_by_text('Capabilities, link observations, and quality', exact=True).click()
                    capabilities = card.get_by_role('region', name='Source capabilities for Browser Fixture Employer')
                    expect(capabilities).to_contain_text('Collection method: FEED')
                    expect(capabilities).to_contain_text('Supported: Job discovery, Job details, Salary extraction, Remote-work metadata, Application links')
                    expect(capabilities).to_contain_text('Unsupported: Direct application, Application status updates')
                    card.get_by_text('Recent discovery and company notes', exact=True).click()
                    expect(card.get_by_text('Imported 2 jobs from 2 feed records.', exact=True)).to_be_visible()
                    expect(card).to_contain_text('Source quality')
                    expect(card).to_contain_text('Freshness')
                    expect(card.locator('.company-source-history')).to_be_visible()
                    expect(card).to_contain_text('COMPANY_SOURCE_REVIEW_REQUIRED')
                    card.get_by_text('Monitoring and automatic collection', exact=True).click()
                    expect(card).to_contain_text('Monitor this reviewed source')
                    self.assertEqual(card.get_by_role('button', name='Run now', exact=True).count(), 0)
                    for label in ['Rediscover','Verify','Edit']:
                        expect(card.get_by_role('button', name=label+' \u2014 unavailable', exact=True)).to_be_disabled()
                    card.get_by_role('button', name='Pin Browser Fixture Employer source', exact=True).click()
                    expect(card).to_contain_text('USER_PINNED')
                    card.get_by_role('button', name='Disable Browser Fixture Employer source', exact=True).click()
                    expect(card.get_by_role('button', name='Enable Browser Fixture Employer source', exact=True)).to_be_enabled()
                    card.get_by_role('button', name='Watch Browser Fixture Employer source', exact=True).click()
                    expect(card).to_contain_text('USER_WATCHED')
                    page.reload(wait_until='domcontentloaded')
                    page.get_by_role('button', name='Sources', exact=True).click()
                    expect(card).to_contain_text('USER_PINNED')
                    expect(card).to_contain_text('USER_WATCHED')
                    expect(card.get_by_role('button', name='Enable Browser Fixture Employer source', exact=True)).to_be_enabled()
                    card.get_by_text('Capabilities, link observations, and quality', exact=True).click()
                    card.locator('details.source-quality-limitations > summary').click()
                    expect(capabilities).to_contain_text('Collection method: FEED')
                    expect(card).to_contain_text('Historical uptime is observed attempt availability')
                    card.get_by_text('View Evidence', exact=True).click()
                    expect(card.locator('pre')).to_be_visible()
                    expect(card.locator('pre')).to_contain_text('COMPANY_FEED_IMPORT_COMPLETE')
                    origin_card = page.locator(f'[data-source-id="{origin_fixture["learned"]["id"]}"]')
                    expect(origin_card).to_be_visible()
                    origin_card.get_by_text('Recent discovery and company notes', exact=True).click()
                    expect(origin_card.get_by_text(
                        f'Discovered from Remotive job {origin_fixture["origin_job_id"]}.', exact=True)).to_be_visible()
                    origin_card.get_by_text('View Evidence', exact=True).click()
                    expect(origin_card.locator('pre')).to_contain_text('Remotive')
                    expect(origin_card.locator('pre')).to_contain_text(origin_fixture['origin_job_id'])
                    self.assertNotIn('discovery_request_id', origin_card.locator('pre').inner_text())
                    self.assertNotIn('discovery_operation_id', origin_card.locator('pre').inner_text())
                    self.assertNotIn('https://remotive.com/api/remote-jobs', origin_card.locator('pre').inner_text())
                    page.locator('#active-profile').select_option('other-fixture')
                    page.get_by_role('button', name='Sources', exact=True).click()
                    other_origin_card = page.locator(f'[data-source-id="{origin_fixture["learned"]["id"]}"]')
                    expect(other_origin_card).to_be_visible()
                    other_origin_card.get_by_text('View Evidence', exact=True).click()
                    self.assertNotIn(origin_fixture['origin_job_id'], other_origin_card.locator('pre').inner_text())
                    page.locator('#active-profile').select_option('fixture')
                    page.get_by_role('button', name='Sources', exact=True).click()
                    for label in ['Unpin','Enable','Unwatch']:
                        card.get_by_role('button', name=f'{label} Browser Fixture Employer source', exact=True).click()
                        expect(page.get_by_role('status').filter(has_text='Company source preference saved.')).to_be_visible()
                    expect(card).to_contain_text('NORMAL')
                    expect(card).to_contain_text('AUTO_DISCOVERED')
                    expect(card.get_by_role('button', name='Disable Browser Fixture Employer source', exact=True)).to_be_enabled()
                    page.set_viewport_size({'width':390,'height':844})
                    expect(card).to_be_visible()
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 390)
                    graph = page.get_by_role('region', name='Source relationship graph')
                    graph.locator('.source-relationship-graph > summary').click()
                    graph_map = graph.get_by_role('region', name='Relationship map')
                    self.assertGreater(graph_map.evaluate('(element) => element.scrollWidth'),
                                       graph_map.evaluate('(element) => element.clientWidth'))
                    graph_map.get_by_role('button').first.click()
                    expect(graph.get_by_role('complementary', name='Selected graph item')).to_be_visible()
                    expect(page.locator('.layout')).to_have_attribute('data-operation-mode','PERSONAL')
                    self.assertEqual(page.get_by_role('button', name='Submit to local mock', exact=True).count(),0)
                    self.assertEqual(errors,[])
                    self.assertEqual(external,[])
                    output = os.environ.get('MJOBS_UI_EVIDENCE_DIR')
                    if output:
                        target=Path(output); target.mkdir(parents=True,exist_ok=True)
                        page.screenshot(path=str(target/'company-sources-mobile.png'),full_page=True)
                        page.set_viewport_size({'width':1365,'height':1000})
                        page.screenshot(path=str(target/'company-sources-desktop.png'),full_page=True)
                    context.close()
                    browser.close()
                with store.engine.connect() as c:
                    saved=c.execute(select(m.company_sources).where(m.company_sources.c.id==source['id'])).mappings().one()
                self.assertEqual(saved['priority'],'NORMAL')
                self.assertTrue(saved['enabled'])
                self.assertEqual(saved['origin'],'AUTO_DISCOVERED')
            finally:
                server.should_exit = True
                thread.join(timeout=10)
                sock.close()
                store.engine.dispose()
                self.assertFalse(thread.is_alive(), 'Isolated test API must stop')


if __name__ == '__main__':
    unittest.main()
