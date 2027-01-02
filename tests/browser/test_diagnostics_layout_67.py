"""Targeted Diagnostics presentation checks for UI/UX item 67.

Uses an isolated temporary SQLite fixture, built apps/web/dist, loopback-only
FastAPI and decorated synthetic health metadata only. No persistent server,
external request, real diagnostic folder or real profile data is used.
"""
from __future__ import annotations

from copy import deepcopy
import json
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
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]

SOURCES = [{
    'id': 'source-synthetic-northstar',
    'name': 'Northstar Careers Feed',
    'provider': 'greenhouse',
    'tenant': 'northstar-synthetic',
    'enabled': True,
    'health_status': 'FAILED',
    'last_error': 'SOURCE_RATE_LIMITED',
}]

AI_DEAD_LETTER = {
    'id': 'operation-ai-evaluate-synthetic',
    'entity_id': 'fixture',
    'kind': 'AI_EVALUATE',
    'state': 'DEAD_LETTERED',
    'error': 'AI_PROVIDER_UNAVAILABLE',
    'error_category': 'AI_PROVIDER_UNAVAILABLE',
    'attempt_count': 3,
    'updated_at': '2026-12-01T09:22:00Z',
    'retryable': True,
    'retry_blocked_reason': None,
    'params': {'job_id': 'job-synthetic-002'},
}

BROWSER_FAILURE = {
    'id': 'operation-browser-dry-run-synthetic',
    'entity_id': 'fixture',
    'kind': 'APPLICATION_DRY_RUN',
    'state': 'FAILED',
    'error': 'BROWSER_TIMEOUT',
    'error_category': 'BROWSER_FAILURE',
    'attempt_count': 1,
    'updated_at': '2026-12-01T09:14:00Z',
    'retryable': False,
    'retry_blocked_reason': 'BROWSER_RELEASE_UNCONFIRMED',
    'params': {'job_id': 'job-synthetic-001'},
}

ATS_EVENT = {
    'id': 'event-ats-synthetic',
    'event_type': 'COMPANY_DISCOVERY_ATTEMPT',
    'summary': 'Company discovery attempt needs review.',
    'timestamp': '2026-12-01T09:05:00Z',
    'details': {
        'company': 'Harborlight Example',
        'attempt_state': 'FAILED',
        'attempt_count': 1,
        'error': 'The careers system needs a manual review.',
        'triggers': ['Previously unseen company'],
        'ats_provider': None,
        'confidence': None,
        'confidence_basis': None,
        'evidence': [],
        'source_created': False,
        'results': None,
    },
}

DISCOVERY_REQUEST = {
    'id': 'request-company-review-synthetic',
    'revision': 2,
    'company_name': 'Harborlight Example',
    'job_title': 'Platform Engineer',
    'reasons': ['HIGH_MATCH_JOB', 'PREVIOUSLY_UNSEEN_COMPANY'],
    'highest_match_score': 0.92,
    'status': 'FAILED',
    'reason': 'SOURCE_REVIEW_REQUIRED',
    'selected_website': 'https://harborlight.example/careers',
    'authorization': None,
    'operation_id': 'operation-company-discovery-synthetic',
    'last_seen_at': '2026-12-01T09:06:00Z',
}

CONTRAST_JS = """
const rgb = value => {
  const match = String(value).match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/);
  return match ? [Number(match[1]), Number(match[2]), Number(match[3])] : null;
};
const luminance = value => {
  const channels = rgb(value).map(channel => {
    const normalized = channel / 255;
    return normalized <= 0.04045 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
};
const ratio = (foreground, background) => {
  const first = luminance(foreground), second = luminance(background);
  const high = Math.max(first, second), low = Math.min(first, second);
  return (high + 0.05) / (low + 0.05);
};
"""


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class DiagnosticsLayout67BrowserTests(unittest.TestCase):
    def _serve_and_seed(self, root: Path):
        store = Store(f"sqlite:///{(root / 'diagnostics-layout.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode('PERSONAL')
        profile = deepcopy(PROFILE)
        profile['name'] = 'Morgan Example'
        profile['email'] = 'morgan@example.test'
        store.save_profile(profile)
        app = create_app(
            store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
            operation_mode='PERSONAL',
        )
        sock = bound_browser_socket()
        origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                server.should_exit = True
                self.fail('Isolated Diagnostics layout API did not start')
            time.sleep(0.02)
        return store, server, thread, origin

    def _install_routes(self, context, origin: str, external: list[str], healthy: bool = False):
        def handle(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
                return
            path = url.path
            if path == '/sources':
                body = {'sources': [] if healthy else SOURCES}
            elif path == '/operations':
                body = {
                    'operations': [] if healthy else [BROWSER_FAILURE, AI_DEAD_LETTER],
                    'queue_depth': {'pending': 0, 'running': 0,
                                    'dead_lettered': 0 if healthy else 1,
                                    'retry_waiting': 0},
                }
            elif path == '/operations/dead-letter-queue':
                body = {'count': 0 if healthy else 1,
                        'operations': [] if healthy else [AI_DEAD_LETTER]}
            elif path == '/profiles/fixture/company-discovery/activity':
                body = {'profile_id': 'fixture', 'events': [] if healthy else [ATS_EVENT]}
            elif path == '/company-discovery/requests':
                body = {'requests': [] if healthy else [DISCOVERY_REQUEST]}
            else:
                route.continue_()
                return
            route.fulfill(status=200, content_type='application/json', body=json.dumps(body))

        context.route('**/*', handle)

    def _open_diagnostics(self, page, origin: str, theme: str = 'light'):
        page.goto(origin, wait_until='domcontentloaded')
        page.evaluate(
            "({theme}) => { localStorage.setItem('mjobs-profile', 'fixture');"
            " localStorage.setItem('mjobs-theme', theme); }",
            {'theme': theme},
        )
        page.reload(wait_until='domcontentloaded')
        setup_later = page.get_by_role('button', name='Set up later', exact=True)
        if setup_later.count() and setup_later.first.is_visible():
            setup_later.first.click()
        navigate_to_tab(page, 'Diagnostics')
        page.locator('.diagnostics-view').wait_for(state='visible')
        page.wait_for_timeout(120)

    def test_presentation_hierarchy_anchor_disclosures_and_contrast(self):
        with tempfile.TemporaryDirectory(
            prefix='mjobs-diagnostics-67-', ignore_cleanup_errors=True,
        ) as directory:
            store, server, thread, origin = self._serve_and_seed(Path(directory))
            external: list[str] = []
            page_errors: list[str] = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for theme in ('light', 'dark'):
                            for width, height, mobile in ((1440, 900, False), (390, 844, True)):
                                with self.subTest(theme=theme, width=width):
                                    context = browser.new_context(
                                        viewport={'width': width, 'height': height},
                                        device_scale_factor=1,
                                        color_scheme=theme,
                                    )
                                    self._install_routes(context, origin, external)
                                    page = context.new_page()
                                    page.on('pageerror', lambda error: page_errors.append(str(error)))
                                    try:
                                        self._open_diagnostics(page, origin, theme)
                                        view = page.locator('.diagnostics-view')
                                        self.assertEqual(str(view.locator('.diagnostics-summary-stat.is-urgent dd').text_content()), '5')
                                        labels = page.evaluate("""() => Array.from(
                                          document.querySelectorAll('[aria-label="Diagnostics summary"] dt')
                                        ).map(item => item.textContent.trim())""")
                                        self.assertEqual(labels, [
                                            'Active failures', 'Retry available',
                                            'Monitored workflows clear', 'Profile scope',
                                        ])
                                        metrics = page.evaluate("""() => {
                                          const root = document.querySelector('.diagnostics-view');
                                          const topbar = document.querySelector('.app-topbar');
                                          const heading = root.querySelector('.page-header h2');
                                          const topbarRect = topbar?.getBoundingClientRect();
                                          const headingRect = heading.getBoundingClientRect();
                                          const rootRect = root.getBoundingClientRect();
                                          const overflowing = Array.from(root.querySelectorAll('*')).filter(el => {
                                            const box = el.getBoundingClientRect();
                                            return box.width > 0 && box.height > 0
                                              && (box.right > window.innerWidth + 1 || box.left < -1);
                                          }).map(el => `${el.tagName}.${el.className}`);
                                          return {
                                            innerWidth: window.innerWidth,
                                            scrollWidth: document.documentElement.scrollWidth,
                                            rootRight: Math.round(rootRect.right),
                                            rootScrollWidth: root.scrollWidth,
                                            rootClientWidth: root.clientWidth,
                                            overflowing,
                                            topbar: topbarRect ? {
                                              height: Math.round(topbarRect.height),
                                              bottom: Math.round(topbarRect.bottom),
                                              position: getComputedStyle(topbar).position,
                                            } : null,
                                            headingTop: Math.round(headingRect.top),
                                            headingVisible: topbarRect
                                              ? headingRect.top >= topbarRect.bottom - 1
                                              : headingRect.top >= 0,
                                            scrollMarginTop: getComputedStyle(root).scrollMarginTop,
                                            topbarOffset: root.style.getPropertyValue('--diagnostics-topbar-offset').trim(),
                                            initialControlsVisible: (() => {
                                              if (!topbarRect) return [];
                                              const targets = [
                                                heading,
                                                Array.from(root.querySelectorAll('button'))
                                                  .find(button => button.textContent.trim() === 'Open Sources'),
                                                Array.from(root.querySelectorAll('button'))
                                                  .find(button => button.textContent.trim() === 'Refresh diagnostics'),
                                              ];
                                              return targets.map(el => {
                                                if (!el) return null;
                                                const box = el.getBoundingClientRect();
                                                const x = Math.min(window.innerWidth - 2, Math.max(2, box.left + box.width / 2));
                                                const y = Math.min(window.innerHeight - 2, Math.max(2, box.top + box.height / 2));
                                                const hit = document.elementFromPoint(x, y);
                                                return {
                                                  text: el.textContent.trim(),
                                                  belowTopbar: box.top >= topbarRect.bottom - 1,
                                                  hitSelf: !!hit && (hit === el || el.contains(hit) || hit.contains(el)),
                                                };
                                              });
                                            })(),
                                            retentionOpen: document.querySelector('.diagnostics-retention-disclosure')?.hasAttribute('open'),
                                            healthOpen: document.querySelector('.diagnostics-health-disclosure')?.hasAttribute('open'),
                                            rowDetailsOpen: Array.from(document.querySelectorAll('.diagnostics-details'))
                                              .some(details => details.hasAttribute('open')),
                                            retentionHiddenAtRest: (() => {
                                              const note = document.querySelector('.diagnostics-retention-note');
                                              if (typeof note.checkVisibility === 'function') {
                                                return !note.checkVisibility({
                                                  checkOpacity: true,
                                                  checkVisibilityCSS: true,
                                                });
                                              }
                                              return getComputedStyle(note).display === 'none'
                                                || note.getClientRects().length === 0;
                                            })(),
                                            buttons: Array.from(root.querySelectorAll('button')).map(button => ({
                                              text: button.textContent.trim(),
                                              height: Math.round(button.getBoundingClientRect().height),
                                              className: button.className,
                                            })),
                                            contrast: (() => {
                                              const urgent = document.querySelector('.diagnostics-summary-stat.is-urgent');
                                              const code = document.querySelector('.diagnostics-code');
                                              const urgentBg = getComputedStyle(urgent).backgroundColor;
                                              const codeBg = getComputedStyle(code).backgroundColor;
                                              return {
                                                urgentLabel: ratio(getComputedStyle(urgent.querySelector('dt')).color, urgentBg),
                                                urgentValue: ratio(getComputedStyle(urgent.querySelector('dd')).color, urgentBg),
                                                code: ratio(getComputedStyle(code).color, codeBg),
                                              };
                                            })(),
                                          };
                                        }""".replace('return {', CONTRAST_JS + '\nreturn {'))
                                        self.assertEqual(metrics['overflowing'], [])
                                        self.assertLessEqual(metrics['rootRight'], metrics['innerWidth'])
                                        self.assertLessEqual(metrics['rootScrollWidth'], metrics['rootClientWidth'])
                                        self.assertTrue(metrics['headingVisible'], metrics['headingTop'])
                                        self.assertEqual(len(metrics['initialControlsVisible']), 3)
                                        for control in metrics['initialControlsVisible']:
                                            self.assertIsNotNone(control)
                                            self.assertTrue(control['belowTopbar'], control)
                                            self.assertTrue(control['hitSelf'], control)
                                        if mobile:
                                            self.assertEqual(metrics['topbar']['position'], 'sticky')
                                            self.assertGreaterEqual(
                                                metrics['headingTop'],
                                                metrics['topbar']['bottom'],
                                            )
                                            self.assertTrue(metrics['topbarOffset'].endswith('px'))
                                            self.assertGreaterEqual(
                                                float(metrics['topbarOffset'][:-2]),
                                                metrics['topbar']['height'],
                                            )
                                        else:
                                            self.assertEqual(metrics['topbarOffset'], '')
                                            self.assertEqual(metrics['scrollMarginTop'], '0px')
                                        self.assertFalse(metrics['retentionOpen'])
                                        self.assertFalse(metrics['healthOpen'])
                                        self.assertFalse(metrics['rowDetailsOpen'])
                                        self.assertTrue(metrics['retentionHiddenAtRest'])
                                        for name in ('urgentLabel', 'urgentValue', 'code'):
                                            self.assertGreaterEqual(metrics['contrast'][name], 4.5, name)
                                        buttons = {button['text']: button for button in metrics['buttons']}
                                        self.assertIn('ui-button-primary', buttons['Retry']['className'])
                                        self.assertIn('ui-button-quiet', buttons['Dismiss']['className'])
                                        if mobile:
                                            for button in metrics['buttons']:
                                                self.assertGreaterEqual(button['height'], 44, button['text'])
                                            summaries = page.locator('.diagnostics-view details > summary')
                                            self.assertGreater(summaries.count(), 0)
                                            for index in range(summaries.count()):
                                                self.assertGreaterEqual(
                                                    round(summaries.nth(index).bounding_box()['height']), 44,
                                                )
                                        else:
                                            self.assertGreaterEqual(buttons['Open Job']['height'], 32)

                                        # Native keyboard disclosures keep focus and expose a visible outline.
                                        for selector, expected_text in (
                                            ('.diagnostics-health-disclosure > summary', 'Show 2 clear workflows'),
                                            ('.diagnostics-retention-disclosure > summary', 'Record limits and retention'),
                                        ):
                                            summary = page.locator(selector)
                                            summary.focus()
                                            page.keyboard.press('Enter')
                                            state = page.evaluate("""() => {
                                              const active = document.activeElement;
                                              const details = active?.closest('details');
                                              const style = active ? getComputedStyle(active) : null;
                                              return {
                                                text: active?.textContent?.trim(),
                                                open: details?.hasAttribute('open') ?? false,
                                                focusVisible: active?.matches(':focus-visible') ?? false,
                                                outlineWidth: style?.outlineWidth,
                                                outlineStyle: style?.outlineStyle,
                                              };
                                            }""")
                                            self.assertEqual(state['text'], expected_text)
                                            self.assertTrue(state['open'])
                                            self.assertTrue(state['focusVisible'])
                                            self.assertEqual(state['outlineWidth'], '3px')
                                            self.assertEqual(state['outlineStyle'], 'solid')
                                            page.keyboard.press('Enter')
                                        first_inspect = page.locator('.diagnostics-details > summary').first
                                        first_inspect.focus()
                                        page.keyboard.press('Enter')
                                        inspect_state = page.evaluate("""() => {
                                          const active = document.activeElement;
                                          const style = active ? getComputedStyle(active) : null;
                                          return {
                                            open: active?.closest('details')?.hasAttribute('open') ?? false,
                                            focusVisible: active?.matches(':focus-visible') ?? false,
                                            outlineWidth: style?.outlineWidth,
                                            outlineStyle: style?.outlineStyle,
                                          };
                                        }""")
                                        self.assertTrue(inspect_state['open'])
                                        self.assertTrue(inspect_state['focusVisible'])
                                        self.assertEqual(inspect_state['outlineWidth'], '3px')
                                        self.assertEqual(inspect_state['outlineStyle'], 'solid')
                                        self.assertNotIn('private.invalid', page.locator('.diagnostics-view').inner_text())
                                    finally:
                                        context.close()

                        # 320px: Diagnostics-owned content must not overflow; the known
                        # shared-shell safety badge edge is outside Diagnostics ownership.
                        context = browser.new_context(viewport={'width': 320, 'height': 800})
                        self._install_routes(context, origin, external)
                        page = context.new_page()
                        page.on('pageerror', lambda error: page_errors.append(str(error)))
                        try:
                            self._open_diagnostics(page, origin, 'light')
                            narrow = page.evaluate("""() => {
                              const root = document.querySelector('.diagnostics-view');
                              const rootRect = root.getBoundingClientRect();
                              const overflowing = Array.from(root.querySelectorAll('*')).filter(el => {
                                const box = el.getBoundingClientRect();
                                return box.width > 0 && box.height > 0
                                  && (box.right > window.innerWidth + 1 || box.left < -1);
                              }).map(el => `${el.tagName}.${el.className}`);
                              const topbar = document.querySelector('.app-topbar').getBoundingClientRect();
                              const heading = root.querySelector('.page-header h2').getBoundingClientRect();
                              const targets = [
                                root.querySelector('.page-header h2'),
                                Array.from(root.querySelectorAll('button'))
                                  .find(button => button.textContent.trim() === 'Open Sources'),
                                Array.from(root.querySelectorAll('button'))
                                  .find(button => button.textContent.trim() === 'Refresh diagnostics'),
                              ];
                              return {
                                overflowing,
                                rootRight: Math.round(rootRect.right),
                                headingVisible: heading.top >= topbar.bottom - 1,
                                rootScrollWidth: root.scrollWidth,
                                rootClientWidth: root.clientWidth,
                                topbarOffset: root.style.getPropertyValue('--diagnostics-topbar-offset').trim(),
                                scrollMarginTop: getComputedStyle(root).scrollMarginTop,
                                initialControlsVisible: targets.map(el => {
                                  if (!el) return null;
                                  const box = el.getBoundingClientRect();
                                  const hit = document.elementFromPoint(
                                    Math.min(window.innerWidth - 2, Math.max(2, box.left + box.width / 2)),
                                    Math.min(window.innerHeight - 2, Math.max(2, box.top + box.height / 2)),
                                  );
                                  return {
                                    text: el.textContent.trim(),
                                    belowTopbar: box.top >= topbar.bottom - 1,
                                    hitSelf: !!hit && (hit === el || el.contains(hit) || hit.contains(el)),
                                  };
                                }),
                              };
                            }""")
                            self.assertEqual(narrow['overflowing'], [])
                            self.assertLessEqual(narrow['rootRight'], 320)
                            self.assertLessEqual(narrow['rootScrollWidth'], narrow['rootClientWidth'])
                            self.assertTrue(narrow['headingVisible'])
                            self.assertTrue(narrow['topbarOffset'].endswith('px'))
                            for control in narrow['initialControlsVisible']:
                                self.assertIsNotNone(control)
                                self.assertTrue(control['belowTopbar'], control)
                                self.assertTrue(control['hitSelf'], control)
                            refresh = page.get_by_role('button', name='Refresh diagnostics', exact=True)
                            refresh.focus()
                            self.assertEqual(
                                page.evaluate("document.activeElement?.textContent?.trim()"),
                                'Refresh diagnostics',
                            )
                        finally:
                            context.close()

                        # Reduced motion removes the disclosure transition without losing focus.
                        context = browser.new_context(
                            viewport={'width': 390, 'height': 844},
                            reduced_motion='reduce',
                        )
                        self._install_routes(context, origin, external)
                        page = context.new_page()
                        page.on('pageerror', lambda error: page_errors.append(str(error)))
                        try:
                            self._open_diagnostics(page, origin, 'light')
                            reduced = page.evaluate("""() => {
                              const summary = document.querySelector('.diagnostics-health-disclosure > summary');
                              const style = getComputedStyle(summary);
                              return {
                                mediaMatches: matchMedia('(prefers-reduced-motion: reduce)').matches,
                                transitionProperty: style.transitionProperty,
                                transitionDuration: style.transitionDuration,
                                scrollBehavior: getComputedStyle(document.documentElement).scrollBehavior,
                              };
                            }""")
                            self.assertTrue(reduced['mediaMatches'])
                            self.assertEqual(reduced['transitionProperty'], 'none')
                            duration = reduced['transitionDuration']
                            seconds = (float(duration.removesuffix('ms')) / 1000
                                       if duration.endswith('ms')
                                       else float(duration.removesuffix('s')))
                            self.assertLessEqual(seconds, 0.001)
                            self.assertEqual(reduced['scrollBehavior'], 'auto')
                        finally:
                            context.close()

                        # Healthy state keeps the workflow health table visible and the
                        # retention note available on demand.
                        for width, height in ((1440, 900), (390, 844)):
                            context = browser.new_context(
                                viewport={'width': width, 'height': height},
                                device_scale_factor=1,
                            )
                            self._install_routes(context, origin, external, healthy=True)
                            page = context.new_page()
                            page.on('pageerror', lambda error: page_errors.append(str(error)))
                            try:
                                self._open_diagnostics(page, origin, 'light')
                                page.get_by_text('Workflow health', exact=True).wait_for(state='visible')
                                healthy = page.evaluate("""() => {
                                  const root = document.querySelector('.diagnostics-view');
                                  const overflowing = Array.from(root.querySelectorAll('*')).filter(el => {
                                    const box = el.getBoundingClientRect();
                                    return box.width > 0 && box.height > 0
                                      && (box.right > window.innerWidth + 1 || box.left < -1);
                                  }).length;
                                  return {
                                    healthDisclosure: document.querySelectorAll('.diagnostics-health-disclosure').length,
                                    summaryRows: document.querySelectorAll('.diagnostics-summary-row').length,
                                    needsAttention: document.body.textContent.includes('Needs attention'),
                                    retentionOpen: document.querySelector('.diagnostics-retention-disclosure')?.hasAttribute('open'),
                                    urgentCount: document.querySelectorAll('.diagnostics-summary-stat.is-urgent').length,
                                    overflow: overflowing,
                                  };
                                }""")
                                self.assertEqual(healthy['healthDisclosure'], 0)
                                self.assertEqual(healthy['summaryRows'], 7)
                                self.assertFalse(healthy['needsAttention'])
                                self.assertFalse(healthy['retentionOpen'])
                                self.assertEqual(healthy['urgentCount'], 0)
                                self.assertEqual(healthy['overflow'], 0)
                            finally:
                                context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                try:
                    store.engine.dispose()
                except Exception:
                    pass
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])


if __name__ == '__main__':
    unittest.main()
