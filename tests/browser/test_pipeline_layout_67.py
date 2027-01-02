"""Focused Pipeline stage workbench presentation checks for UI/UX item 67.

Runs headless Chromium against built apps/web/dist using an isolated temporary
SQLite fixture and loopback-only FastAPI server. Covers stage filter state,
on-demand readiness diagnostics, keyboard focus, compact 390px layout and
truth labels; no external request or persistent process is started.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
import uvicorn

from apps.api.main import create_app
from cli.ui_navigation import navigate_to_tab
from fixtures.browser_ports import bound_browser_socket
from packages.persistence import models as m
from packages.persistence.store import Store, upsert
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]
STAMP = '2026-12-26T05:00:00.000000+00:00'

_FOCUS_STATE_SCRIPT = """() => {
  const el = document.activeElement;
  if (!el) return null;
  const s = getComputedStyle(el);
  return {
    tag: el.tagName,
    text: (el.textContent || '').trim(),
    className: typeof el.className === 'string' ? el.className : '',
    focusVisible: el.matches(':focus-visible'),
    outlineWidth: parseFloat(s.outlineWidth) || 0,
    outlineStyle: s.outlineStyle,
  };
}"""


def _seed(store: Store) -> None:
    store.migrate()
    store.bind_workspace_mode('FIXTURE')
    profile = deepcopy(PROFILE)
    profile['name'] = 'Morgan Example'
    profile['email'] = 'morgan@example.test'
    store.save_profile(profile)
    profile_version = store.profile('fixture')['version']

    def company(identifier: str, name: str) -> dict:
        return {'id': identifier, 'name': name, 'domain': f'{identifier}.example.test'}

    jobs = [
        ('job-platform', 'cedar', 'Platform Engineer', 100, 'ACTIVE', None),
        ('job-ops', 'brightline', 'Product Operations Lead', 91, 'ACTIVE', None),
        ('job-closed', 'fieldnote', 'Technical Writer', 64, 'CLOSED', None),
        ('job-failed', 'harborlight', 'Data Engineer', 82, 'ACTIVE', None),
        ('job-data', 'northstar', 'Senior Data Analyst', None, 'ACTIVE', None),
        ('job-cloud', 'examplesys', 'Cloud Administrator', 52, 'ACTIVE', 'stale-profile-version'),
    ]
    companies = [
        ('cedar', 'Cedar Labs'), ('brightline', 'Brightline Works'),
        ('fieldnote', 'Fieldnote Studio'), ('harborlight', 'Harborlight Systems'),
        ('northstar', 'Northstar Metrics'), ('examplesys', 'Example Systems Inc.'),
    ]
    with store.engine.begin() as connection:
        for identifier, name in companies:
            connection.execute(m.companies.insert(), company(identifier, name))
        for job_id, company_id, title, score, status, match_version in jobs:
            connection.execute(m.jobs.insert(), {
                'id': job_id, 'company_id': company_id, 'requisition': f'REQ-{job_id}',
                'title': title, 'description': 'Synthetic role for layout checks.',
                'skills': ['Python'], 'location': 'Remote', 'remote_type': 'REMOTE',
                'attributes': {'status': status},
            })
            connection.execute(m.routes.insert(), {
                'id': f'route-{job_id}', 'job_id': job_id, 'company_id': company_id,
                'provider': 'greenhouse', 'tenant': 'synthetic',
                'requisition': f'REQ-{job_id}', 'url': f'https://jobs.example.test/{job_id}',
            })
            connection.execute(m.matches.insert(), {
                'id': f'match-{job_id}', 'job_id': job_id, 'profile_id': 'fixture',
                'profile_version': match_version or profile_version,
                'score': score, 'missing': [], 'components': {'skills': 80},
            })
        upsert(connection, m.applications, {
            'id': 'app-data', 'job_id': 'job-data', 'profile_id': 'fixture',
            'profile_version': profile_version, 'route_id': 'route-job-data',
            'target': 'LIVE', 'state': 'PREPARED', 'document_version': 1,
            'fact_ids': ['python', 'sql'], 'trace': [],
            'created_at': STAMP, 'submitted_at': None,
        })
        for kind in ('resume', 'cover-letter'):
            connection.execute(m.documents.insert(), {
                'id': f'doc-data-{kind}', 'application_id': 'app-data',
                'profile_id': 'fixture', 'kind': kind, 'version': 1,
                'profile_version': profile_version, 'template': 'synthetic',
                'sha256': '0' * 64, 'files': {}, 'fact_ids': ['python', 'sql'],
                'created_at': STAMP,
            })
        upsert(connection, m.operations, {
            'id': 'op-failed-preparation', 'kind': 'PREPARE', 'entity_id': 'fixture',
            'params': {'profile_id': 'fixture', 'job_id': 'job-failed'},
            'state': 'FAILED', 'error': 'synthetic failure', 'updated_at': STAMP,
        })


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class PipelineLayout67BrowserTests(unittest.TestCase):
    def test_stage_state_diagnostics_keyboard_focus_and_320_390_1440_layout(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-pipeline-layout-67-') as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'pipeline-layout.db').as_posix()}")
            sock = None
            server = None
            thread = None
            try:
                _seed(store)
                app = create_app(
                    store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
                    operation_mode='FIXTURE',
                )
                sock = bound_browser_socket()
                origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
                server = uvicorn.Server(uvicorn.Config(
                    app, log_level='error', access_log=False, timeout_graceful_shutdown=3,
                ))
                thread = threading.Thread(
                    target=server.run, kwargs={'sockets': [sock]}, daemon=True,
                )
                thread.start()
                deadline = time.monotonic() + 10
                while not server.started:
                    if not thread.is_alive() or time.monotonic() > deadline:
                        self.fail('Isolated Pipeline presentation API did not start')
                    time.sleep(0.02)

                external: list[str] = []
                writes: list[tuple[str, str]] = []
                page_errors: list[str] = []
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        def workbench_metrics(selector: str) -> dict:
                            return page.evaluate(
                                """(selector) => {
                                  const section = document.querySelector(selector);
                                  if (!section) return null;
                                  const rect = section.getBoundingClientRect();
                                  const counts = section.querySelector('.pipeline-stage-counts');
                                  const countsRect = counts ? counts.getBoundingClientRect() : null;
                                  return {
                                    documentWidth: document.documentElement.scrollWidth,
                                    sectionLeft: rect.left,
                                    sectionRight: rect.right,
                                    sectionWidth: rect.width,
                                    sectionScrollWidth: section.scrollWidth,
                                    countsClientWidth: counts ? counts.clientWidth : null,
                                    countsScrollWidth: counts ? counts.scrollWidth : null,
                                    countsRight: countsRect ? countsRect.right : null,
                                  };
                                }""",
                                selector,
                            )

                        def assert_constrained(metrics: dict, label: str) -> None:
                            self.assertIsNotNone(metrics, f'Missing Pipeline workbench for {label}')
                            self.assertLessEqual(
                                metrics['documentWidth'], width,
                                f'{label} page overflows horizontally at {width}px: {metrics}',
                            )
                            self.assertGreaterEqual(metrics['sectionLeft'], 15)
                            self.assertLessEqual(
                                metrics['sectionRight'], width - 15,
                                f'{label} workbench exceeds viewport at {width}px: {metrics}',
                            )
                            self.assertLessEqual(
                                metrics['sectionWidth'], width - 31,
                                f'{label} workbench expands beyond the content column at {width}px: {metrics}',
                            )
                            self.assertLessEqual(
                                metrics['sectionScrollWidth'], metrics['sectionWidth'] + 1,
                                f'{label} workbench internal scroll exceeds its box at {width}px: {metrics}',
                            )
                            self.assertLessEqual(
                                metrics['countsClientWidth'], metrics['sectionWidth'] + 1,
                                f'{label} stage filter strip is wider than its workbench at {width}px: {metrics}',
                            )
                            self.assertLessEqual(
                                metrics['countsRight'], width - 15,
                                f'{label} stage filter strip exceeds viewport at {width}px: {metrics}',
                            )
                            self.assertLessEqual(
                                metrics['countsScrollWidth'], metrics['countsClientWidth'] + 1,
                                f'{label} stage filter chips should wrap inside the strip at {width}px: {metrics}',
                            )

                        for width, height in ((1440, 900), (390, 844), (320, 800)):
                            context = browser.new_context(
                                viewport={'width': width, 'height': height},
                                device_scale_factor=1,
                                service_workers='block',
                            )
                            context.add_init_script(
                                "localStorage.setItem('mjobs-profile','fixture');"
                                "localStorage.setItem('mjobs-theme','light');"
                                "localStorage.setItem('mjobs-first-run-wizard-hidden:fixture','1');"
                            )

                            def local_only(route):
                                request = route.request
                                parsed = urlsplit(request.url)
                                if parsed.netloc != urlsplit(origin).netloc:
                                    external.append(request.url)
                                    route.abort()
                                    return
                                if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
                                    writes.append((request.method, parsed.path))
                                route.continue_()

                            context.route('**/*', local_only)
                            page = context.new_page()
                            page.set_default_timeout(15000)
                            page.on('pageerror', lambda error: page_errors.append(str(error)))
                            response = page.goto(origin, wait_until='domcontentloaded')
                            self.assertIsNotNone(response)
                            self.assertEqual(response.status, 200)
                            navigate_to_tab(page, 'Pipeline')
                            workbench = page.get_by_role('region', name='Pipeline workbench')
                            expect(workbench).to_be_visible()
                            page.wait_for_function(
                                "() => !document.querySelector('.pipeline-workbench[aria-busy=\"true\"]')"
                            )
                            expect(workbench).to_contain_text('Pipeline workbench')

                            # Truth labels stay visible or available on demand.
                            expect(page.get_by_text('External submission OFF').first).to_be_visible()
                            expect(workbench).to_contain_text(
                                'Queue acceptance is not employer submission or confirmation.'
                            )
                            expect(workbench).to_contain_text(
                                'No new source collection or employer submission.'
                            )
                            expect(workbench.get_by_text(
                                'Unknown score — not treated as zero', exact=True,
                            ).first).to_be_visible()

                            assert_constrained(
                                workbench_metrics('#pipeline .pipeline-workbench'),
                                f'Pipeline {width}px',
                            )

                            select = workbench.get_by_role(
                                'combobox', name='Group by readiness', exact=True,
                            )
                            expect(select).to_be_visible()
                            self.assertGreaterEqual(select.bounding_box()['height'], 44 if width <= 390 else 39)

                            # Keyboard focus reaches stage filter chips and applies/toggles scope.
                            select.focus()
                            page.keyboard.press('Tab')
                            focused = page.evaluate(_FOCUS_STATE_SCRIPT)
                            self.assertIn('pipeline-stage-count-item', focused['className'])
                            self.assertTrue(
                                focused['focusVisible'] or focused['outlineWidth'] > 0,
                                f'Stage filter chip missing visible focus: {focused}',
                            )
                            self.assertTrue(focused['text'].startswith('Needs scoring: '))
                            page.keyboard.press('Enter')
                            expect(select).to_have_value('NEEDS_SCORING')
                            expect(workbench.get_by_text(
                                'Showing 2 of 6 displayed jobs in Needs scoring.', exact=True,
                            )).to_be_visible()
                            expect(workbench.get_by_role('region', name='Needs scoring')).to_be_visible()
                            expect(workbench.get_by_role('region', name='Ready to prepare')).to_have_count(0)
                            active_chip = workbench.locator(
                                '.pipeline-stage-count-item[aria-pressed="true"]',
                            )
                            expect(active_chip).to_have_count(1)
                            page.keyboard.press('Enter')
                            expect(select).to_have_value('ALL')
                            expect(workbench.locator('.pipeline-filter-status')).to_have_count(0)
                            if width == 320:
                                page.keyboard.press('Tab')
                                focused_second = page.evaluate(_FOCUS_STATE_SCRIPT)
                                self.assertTrue(focused_second['text'].startswith('Needs review: '))
                                page.keyboard.press('Tab')
                                focused_third = page.evaluate(_FOCUS_STATE_SCRIPT)
                                self.assertTrue(focused_third['text'].startswith('Ready to prepare: '))
                                page.keyboard.press('Enter')
                                expect(select).to_have_value('READY_TO_PREPARE')
                                expect(workbench.get_by_text(
                                    'Showing 2 of 6 displayed jobs in Ready to prepare.', exact=True,
                                )).to_be_visible()
                                chip_bounds = page.evaluate(
                                    """() => {
                                      const element = document.activeElement;
                                      const strip = element.closest('.pipeline-stage-counts');
                                      const chip = element.getBoundingClientRect();
                                      const bounds = strip.getBoundingClientRect();
                                      return {
                                        chipLeft: chip.left, chipRight: chip.right,
                                        chipTop: chip.top, chipBottom: chip.bottom,
                                        stripLeft: bounds.left, stripRight: bounds.right,
                                        stripTop: bounds.top, stripBottom: bounds.bottom,
                                      };
                                    }"""
                                )
                                self.assertGreaterEqual(chip_bounds['chipLeft'], chip_bounds['stripLeft'] - 1)
                                self.assertLessEqual(chip_bounds['chipRight'], chip_bounds['stripRight'] + 1)
                                self.assertGreaterEqual(chip_bounds['chipTop'], chip_bounds['stripTop'] - 1)
                                self.assertLessEqual(chip_bounds['chipBottom'], chip_bounds['stripBottom'] + 1)
                                page.keyboard.press('Enter')
                                expect(select).to_have_value('ALL')

                            # Readiness diagnostics are native, closed by default and keyboard operable.
                            closed_row = workbench.locator('.pipeline-record-row').filter(
                                has_text='Technical Writer',
                            )
                            closed_details = closed_row.locator('details.pipeline-diagnostics')
                            expect(closed_details).to_have_count(1)
                            expect(closed_details).to_have_js_property('open', False)
                            closed_summary = closed_details.locator('summary')
                            expect(closed_summary).to_contain_text('Readiness details')
                            expect(closed_summary).to_contain_text('2 reasons')
                            closed_message = closed_row.get_by_text(
                                'This job is marked closed, filled, expired, or removed.', exact=True,
                            )
                            expect(closed_message).to_be_hidden()
                            closed_summary.focus()
                            page.keyboard.press('Enter')
                            expect(closed_details).to_have_js_property('open', True)
                            expect(closed_message).to_be_visible()
                            focused_summary = page.evaluate(_FOCUS_STATE_SCRIPT)
                            self.assertEqual(focused_summary['tag'], 'SUMMARY')
                            self.assertTrue(
                                focused_summary['focusVisible'] or focused_summary['outlineWidth'] > 0,
                                f'Diagnostics summary missing visible focus: {focused_summary}',
                            )
                            page.keyboard.press('Enter')
                            expect(closed_details).to_have_js_property('open', False)
                            expect(closed_message).to_be_hidden()
                            page.keyboard.press('Enter')
                            expect(closed_details).to_have_js_property('open', True)
                            expect(closed_row.get_by_role(
                                'button', name='Prepare application documents', exact=True,
                            )).to_have_count(0)

                            failed_row = workbench.locator('.pipeline-record-row').filter(
                                has_text='Data Engineer',
                            )
                            failed_details = failed_row.locator('details.pipeline-diagnostics')
                            failed_summary = failed_details.locator('summary')
                            failed_summary.focus()
                            page.keyboard.press('Enter')
                            expect(failed_details).to_have_js_property('open', True)
                            expect(failed_row.get_by_text(
                                'The last preparation attempt failed and needs review.', exact=True,
                            )).to_be_visible()
                            expect(failed_row.get_by_role(
                                'button', name='Prepare application documents', exact=True,
                            )).to_have_count(0)

                            # Ready rows expose their prepare action and single reason disclosure.
                            ready_row = workbench.locator('.pipeline-record-row').filter(
                                has_text='Platform Engineer',
                            )
                            expect(ready_row.get_by_role(
                                'button', name='Prepare application documents', exact=True,
                            )).to_be_visible()

                            if width <= 390:
                                # Compact mobile: touch-sized controls, no row/history overlap.
                                for button in workbench.locator('button').all():
                                    if not button.is_visible():
                                        continue
                                    box = button.bounding_box()
                                    self.assertIsNotNone(box)
                                    self.assertGreaterEqual(
                                        box['height'], 44,
                                        f'Workbench button below 44px touch height: {button.inner_text()}',
                                    )
                                for summary in workbench.locator(
                                    'details.pipeline-diagnostics > summary',
                                ).all():
                                    box = summary.bounding_box()
                                    self.assertIsNotNone(box)
                                    self.assertGreaterEqual(box['height'], 32)
                                history = page.get_by_role(
                                    'region', name='Application history', exact=True,
                                )
                                expect(history).to_be_visible()
                                history_row = history.locator('.pipeline-history-row').first
                                expect(history_row).to_be_visible()
                                row_rect = history_row.bounding_box()
                                cells = history_row.locator('.record-cell').all()
                                rects = [cell.bounding_box() for cell in cells]
                                self.assertTrue(all(rect for rect in rects))
                                for rect in rects:
                                    self.assertGreaterEqual(rect['x'], row_rect['x'] - 1)
                                    self.assertLessEqual(
                                        rect['x'] + rect['width'], width + 1,
                                        f'History cell exceeds {width}px viewport: {rect}',
                                    )
                                for first_index, first in enumerate(rects):
                                    for second in rects[first_index + 1:]:
                                        x_overlap = min(first['x'] + first['width'],
                                                        second['x'] + second['width']) - max(first['x'], second['x'])
                                        y_overlap = min(first['y'] + first['height'],
                                                        second['y'] + second['height']) - max(first['y'], second['y'])
                                        self.assertFalse(
                                            x_overlap > 1 and y_overlap > 1,
                                            f'History cells overlap at {width}px: {first} / {second}',
                                        )
                                refresh_history = history.get_by_role(
                                    'button', name='Refresh history', exact=True,
                                )
                                self.assertGreaterEqual(refresh_history.bounding_box()['height'], 44)
                                open_application = history_row.get_by_role(
                                    'button', name='Open application', exact=False,
                                )
                                self.assertGreaterEqual(open_application.bounding_box()['height'], 44)

                            # The same Pipeline component embedded in Applications stays contained.
                            navigate_to_tab(page, 'Applications')
                            embed = page.locator(
                                '.applications-screen .app-workbench-section .pipeline-workbench',
                            )
                            embed.wait_for(state='visible')
                            page.wait_for_function(
                                "() => !document.querySelector("
                                "'.applications-screen .pipeline-workbench[aria-busy=\"true\"]')"
                            )
                            expect(embed).to_contain_text('Pipeline workbench')
                            expect(page.get_by_text('External submission OFF').first).to_be_visible()
                            expect(embed).to_contain_text(
                                'Queue acceptance is not employer submission or confirmation.'
                            )
                            expect(embed).to_contain_text(
                                'No new source collection or employer submission.'
                            )
                            expect(embed.get_by_text(
                                'Unknown score — not treated as zero', exact=True,
                            ).first).to_be_visible()
                            expect(embed.get_by_role(
                                'button', name='Open existing application',
                            )).to_have_count(1)
                            assert_constrained(
                                workbench_metrics(
                                    '.applications-screen .app-workbench-section .pipeline-workbench',
                                ),
                                f'Applications embed {width}px',
                            )
                            embed_select = embed.get_by_role(
                                'combobox', name='Group by readiness', exact=True,
                            )
                            expect(embed_select).to_be_visible()
                            embed_select.focus()
                            page.keyboard.press('Tab')
                            focused_embed_chip = page.evaluate(_FOCUS_STATE_SCRIPT)
                            self.assertIn('pipeline-stage-count-item', focused_embed_chip['className'])
                            self.assertTrue(
                                focused_embed_chip['focusVisible'] or focused_embed_chip['outlineWidth'] > 0,
                                f'Embed stage filter chip missing visible focus: {focused_embed_chip}',
                            )
                            page.keyboard.press('Enter')
                            expect(embed_select).to_have_value('NEEDS_SCORING')
                            expect(embed).to_contain_text(
                                'Showing 2 of 6 displayed jobs in Needs scoring.'
                            )
                            page.keyboard.press('Enter')
                            expect(embed_select).to_have_value('ALL')
                            embed_closed_row = embed.locator('.pipeline-record-row').filter(
                                has_text='Technical Writer',
                            )
                            embed_details = embed_closed_row.locator('details.pipeline-diagnostics')
                            expect(embed_details).to_have_js_property('open', False)
                            embed_summary = embed_details.locator('summary')
                            embed_summary.focus()
                            page.keyboard.press('Enter')
                            expect(embed_details).to_have_js_property('open', True)
                            expect(embed_closed_row.get_by_text(
                                'This job is marked closed, filled, expired, or removed.', exact=True,
                            )).to_be_visible()
                            page.keyboard.press('Enter')
                            expect(embed_details).to_have_js_property('open', False)
                            expect(embed_closed_row.get_by_text(
                                'This job is marked closed, filled, expired, or removed.', exact=True,
                            )).to_be_hidden()
                            context.close()
                    finally:
                        browser.close()
                self.assertEqual(external, [])
                self.assertEqual(writes, [])
                self.assertEqual(page_errors, [])
            finally:
                if server is not None:
                    server.should_exit = True
                if thread is not None:
                    thread.join(timeout=10)
                if sock is not None:
                    sock.close()
                store.engine.dispose()


if __name__ == '__main__':
    unittest.main()
