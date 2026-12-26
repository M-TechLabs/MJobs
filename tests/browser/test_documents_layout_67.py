"""Targeted Documents layout regressions for UI/UX item 67.

Uses an isolated temporary SQLite fixture, built apps/web/dist, loopback-only
mounted Chromium and synthetic compatibility evidence. No persistent server,
external request or real profile data is used.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from itertools import product
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]

LONG_SOURCE = (
    'https://example.test/compatibility/evidence/'
    + '/'.join(['synthetic-segment-with-a-long-name'] * 6)
    + '/profile-source.json'
)
LONG_HASH = 'a1b2c3d4' * 8
SYNTHETIC_PROFILES = {
    'owner_profile_id': 'fixture',
    'as_of': None,
    'supported_ats_providers': ['greenhouse'],
    'profiles': [{
        'ats_profile_id': 'ats-synthetic-profile-with-a-long-identifier',
        'provider': 'greenhouse',
        'applicability': 'GENERIC_FORMAT',
        'version': '2026.12-synthetic',
        'effective_from': '2026-01-01',
        'expires_on': '2027-01-01',
        'validity': 'ACTIVE',
        'rules': [{
            'id': 'RULE-SYNTHETIC-LONG-IDENTIFIER-001',
            'scope': 'GENERIC',
            'evaluator': 'synthetic_evaluator',
            'confidence': 0.9,
            'explanation': 'Synthetic rule explanation that stays readable when wrapped.',
            'evidence_refs': ['EVIDENCE-SYNTHETIC-LONG-IDENTIFIER-001'],
        }],
        'evidence': [{
            'id': 'EVIDENCE-SYNTHETIC-LONG-IDENTIFIER-001',
            'source': LONG_SOURCE,
            'sha256': LONG_HASH,
        }],
        'limitations': ['Synthetic limitation for layout testing only.'],
    }],
}


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class DocumentsLayout67BrowserTests(unittest.TestCase):
    def _serve_and_seed(self, root: Path):
        store = Store(f"sqlite:///{(root / 'documents-layout.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode('PERSONAL')
        profile = deepcopy(PROFILE)
        profile['name'] = 'Morgan Example'
        profile['email'] = 'morgan@example.test'
        store.save_profile(profile)
        save_resume(
            store, root, profile['id'], 'morgan-example-base-resume.txt', 'text/plain',
            b'Synthetic fictional base resume for layout checks.\n',
            label='Platform resume', document_kind='BASE_RESUME',
        )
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
                self.fail('Isolated Documents layout API did not start')
            time.sleep(0.02)
        return store, server, thread, origin

    def _install_routes(self, context, origin: str, external: list[str],
                        archive_error: bool = False):
        def handle(route):
            url = urlsplit(route.request.url)
            if url.netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
                return
            if url.path.endswith('/ats-resume-compatibility/profiles'):
                route.fulfill(
                    status=200, content_type='application/json',
                    body=json.dumps(SYNTHETIC_PROFILES),
                )
                return
            if (archive_error
                    and url.path == '/profiles/fixture/document-library'
                    and 'include_archived=true' in url.query):
                route.fulfill(
                    status=503, content_type='application/json',
                    body=json.dumps({'detail': 'Synthetic archive warning'}),
                )
                return
            route.continue_()

        context.route('**/*', handle)

    def _open_documents(self, page, origin: str, width: int):
        page.goto(origin, wait_until='domcontentloaded')
        page.evaluate("localStorage.setItem('mjobs-profile', 'fixture')")
        page.reload(wait_until='domcontentloaded')
        if width <= 780:
            page.locator('.mobile-bottom-nav button').last.click()
            page.locator('.more-sheet-item[data-navigation-destination="Documents"]').click()
        else:
            page.get_by_role('button', name='Documents', exact=True).click()
        section = page.locator('section#documents.documents-screen')
        section.wait_for(state='visible')
        setup_later = page.get_by_role('button', name='Set up later', exact=True)
        if setup_later.count() and setup_later.first.is_visible():
            setup_later.first.click()
        section.get_by_text('Platform resume', exact=True).first.wait_for(state='visible')
        return section

    def _open_nested_evidence(self, page, section):
        section.locator('details.documents-tools-disclosure > summary').click()
        nested = section.locator('.documents-tools-body details.documents-disclosure')
        nested.locator(':scope > summary').click()
        nested.locator('ul').first.wait_for(state='visible')
        return nested

    def test_layout_order_nested_evidence_wrap_and_upload_sticky_bounds(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-layout-67-') as directory:
            root = Path(directory)
            store, server, thread, origin = self._serve_and_seed(root)
            external: list[str] = []
            writes: list[str] = []
            page_errors: list[str] = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        viewports = ((1440, 900), (390, 844), (320, 800))
                        for (width, height), theme, activation in product(
                            viewports, ('light', 'dark'), ('pointer', 'keyboard'),
                        ):
                            context = browser.new_context(
                                viewport={'width': width, 'height': height}, locale='en-US',
                            )
                            context.add_init_script(f"localStorage.setItem('mjobs-theme', '{theme}')")
                            context.on('request', lambda request: writes.append(request.method)
                                       if request.method not in ('GET', 'HEAD', 'OPTIONS') else None)
                            self._install_routes(context, origin, external)
                            page = context.new_page()
                            page.on('pageerror', lambda err: page_errors.append(str(err)))
                            section = self._open_documents(page, origin, width)
                            self.assertEqual(page.locator('html').get_attribute('data-theme'), theme)
                            self.assertTrue(section.locator('.page-header h2').evaluate("""title => {
                              const rect = title.getBoundingClientRect();
                              return title.contains(document.elementFromPoint(
                                rect.left + rect.width / 2, rect.top + rect.height / 2));
                            }"""), f'{width} {theme}: Documents title obscured on arrival')

                            order = page.evaluate("""() => {
                              const actions = document.querySelector('.documents-header-actions');
                              const button = actions?.querySelector('button.ui-button-primary');
                              const label = actions?.querySelector('.documents-language-control');
                              if (!button || !label) return null;
                              const a = button.getBoundingClientRect();
                              const b = label.getBoundingClientRect();
                              const sameRow = Math.abs(a.top - b.top) < Math.min(a.height, b.height) / 2;
                              return {
                                domBefore: !!(button.compareDocumentPosition(label)
                                  & Node.DOCUMENT_POSITION_FOLLOWING),
                                visualBefore: sameRow ? a.left < b.left : a.top < b.top,
                                sameRow,
                                languageVisible: getComputedStyle(label).visibility !== 'hidden'
                                  && b.width > 0 && b.height > 0,
                              };
                            }""")
                            self.assertIsNotNone(order, f'{width}: header order not measurable')
                            self.assertTrue(order['domBefore'], f'{width}: DOM order mismatch')
                            self.assertTrue(order['visualBefore'], f'{width}: visual order mismatch')
                            self.assertTrue(order['languageVisible'], f'{width}: language hidden')

                            nested = self._open_nested_evidence(page, section)
                            text = nested.inner_text()
                            self.assertIn('EVIDENCE-SYNTHETIC-LONG-IDENTIFIER-001', text)
                            self.assertIn('RULE-SYNTHETIC-LONG-IDENTIFIER-001', text)
                            self.assertIn(LONG_SOURCE, text)
                            self.assertIn(LONG_HASH, text)

                            layout = page.evaluate("""() => {
                              const section = document.querySelector('section#documents.documents-screen');
                              const nested = section?.querySelector(
                                '.documents-tools-body details.documents-disclosure');
                              const summaries = [
                                section?.querySelector('.documents-library .documents-disclosure > summary'),
                                nested?.querySelector(':scope > summary'),
                              ];
                              const offenders = Array.from(section?.querySelectorAll('*') || [])
                                .filter(el => !el.closest('svg') && !el.closest('select'))
                                .filter(el => {
                                  const r = el.getBoundingClientRect();
                                  const sr = section.getBoundingClientRect();
                                  return r.width > 0 && r.height > 0
                                    && (r.right > sr.right + 1 || r.left < sr.left - 1);
                                })
                                .map(el => el.tagName + '.' + String(el.className || ''))
                                .slice(0, 8);
                              const truncated = Array.from(section?.querySelectorAll(
                                '.documents-tools-body .documents-disclosure li,'
                                + '.documents-tools-body .documents-disclosure code') || [])
                                .filter(el => {
                                  const style = getComputedStyle(el);
                                  return style.textOverflow === 'ellipsis'
                                    || style.overflow === 'hidden'
                                    || style.display === 'none'
                                    || style.visibility === 'hidden';
                                })
                                .map(el => el.textContent.slice(0, 48));
                              return {
                                sectionOverflow: section.scrollWidth > section.clientWidth + 1,
                                offenders,
                                truncated,
                                summaryDisplays: summaries.map(el => el
                                  ? getComputedStyle(el).display : null),
                                summaryHeights: summaries.map(el => el
                                  ? el.getBoundingClientRect().height : 0),
                              };
                            }""")
                            self.assertFalse(
                                layout['sectionOverflow'],
                                f'{width}: Documents overflow {layout["offenders"]}',
                            )
                            self.assertEqual(layout['offenders'], [], f'{width}: clipped elements')
                            self.assertEqual(layout['truncated'], [], f'{width}: truncated evidence')
                            self.assertEqual(
                                layout['summaryDisplays'], ['list-item', 'list-item'],
                                f'{width}: native disclosure indicators missing',
                            )
                            self.assertTrue(
                                all(height > 0 for height in layout['summaryHeights']),
                                f'{width}: disclosure summaries collapsed',
                            )

                            # Exercise pointer arrival and keyboard activation with long evidence open.
                            upload = page.get_by_role('button', name='Upload document', exact=True)
                            if activation == 'pointer':
                                self._open_documents(page, origin, width)
                                upload.click()
                            else:
                                upload.press('Enter')
                            page.wait_for_timeout(700)
                            bounds = page.evaluate("""() => {
                              const topbar = document.querySelector('.app-topbar');
                              const bottomNav = document.querySelector('.mobile-bottom-nav');
                              const heading = document.querySelector(
                                '#documents-upload .documents-library .ledger-section-heading');
                              const select = document.querySelector(
                                '#documents-upload select[aria-label="Document type"]');
                              const topbarRect = topbar?.getBoundingClientRect();
                              const bottomRect = bottomNav?.getBoundingClientRect();
                              const headingRect = heading?.getBoundingClientRect();
                              const selectRect = select?.getBoundingClientRect();
                              const style = getComputedStyle(select);
                              const ring = style.outlineStyle === 'none' ? 0
                                : parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
                              return {
                                topbarPosition: topbar ? getComputedStyle(topbar).position : null,
                                topBound: topbarRect && topbarRect.bottom > 0
                                  && topbarRect.top <= 4 ? topbarRect.bottom : 0,
                                bottomBound: bottomRect && bottomRect.top < innerHeight
                                  ? bottomRect.top : innerHeight,
                                headingTop: headingRect?.top ?? null,
                                headingBottom: headingRect?.bottom ?? null,
                                selectTop: selectRect?.top ?? null,
                                selectBottom: selectRect?.bottom ?? null,
                                ring,
                                focusHit: document.activeElement === select && document.elementFromPoint(
                                  selectRect.left + selectRect.width / 2,
                                  selectRect.top + selectRect.height / 2) === select,
                                activeTag: document.activeElement?.tagName || null,
                                activeLabel: document.activeElement?.getAttribute('aria-label') || null,
                                scrollMarginTop: document.querySelector('#documents-upload')
                                  ?.style.scrollMarginTop || '',
                              };
                            }""")
                            self.assertIsNotNone(bounds['headingTop'], f'{width}: heading missing')
                            self.assertIsNotNone(bounds['selectTop'], f'{width}: target missing')
                            self.assertEqual(
                                bounds['activeLabel'], 'Document type',
                                f'{width}: focus did not land on the upload control',
                            )
                            self.assertGreaterEqual(
                                bounds['headingTop'], bounds['topBound'] - 1,
                                f'{width}: sticky header covered the library heading {bounds}',
                            )
                            self.assertLessEqual(
                                bounds['headingBottom'], bounds['bottomBound'],
                                f'{width}: library heading behind bottom bar {bounds}',
                            )
                            self.assertTrue(bounds['focusHit'], f'{width} {theme}: obscured focus {bounds}')
                            if activation == 'keyboard':
                                self.assertGreater(bounds['ring'], 0, f'{width}: missing keyboard outline')
                            self.assertGreaterEqual(
                                bounds['selectTop'] - bounds['ring'], bounds['topBound'] - 1,
                                f'{width}: sticky header covered focused target {bounds}',
                            )
                            self.assertLessEqual(
                                bounds['selectBottom'] + bounds['ring'], bounds['bottomBound'] + 1,
                                f'{width}: focused target covered by bottom bar {bounds}',
                            )
                            if width <= 780:
                                self.assertEqual(bounds['topbarPosition'], 'sticky')
                                self.assertNotEqual(bounds['scrollMarginTop'], '')
                            context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()
            self.assertEqual(external, [])
            self.assertEqual(writes, [])
            self.assertEqual(page_errors, [])

    def test_short_landscape_upload_keeps_library_title_and_focus_clear(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-documents-landscape-') as directory:
            store, server, thread, origin = self._serve_and_seed(Path(directory))
            external, writes, errors = [], [], []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for (width, height), dpr, theme in product(
                            ((640, 360), (720, 450)), (1, 2), ('light', 'dark'),
                        ):
                            with self.subTest(size=(width, height), dpr=dpr, theme=theme):
                                context = browser.new_context(
                                    viewport={'width': width, 'height': height},
                                    device_scale_factor=dpr, locale='en-US', service_workers='block',
                                )
                                context.add_init_script(f"localStorage.setItem('mjobs-theme', '{theme}')")
                                context.on('request', lambda req: writes.append(req.method)
                                           if req.method not in ('GET', 'HEAD', 'OPTIONS') else None)
                                self._install_routes(context, origin, external)
                                page = context.new_page()
                                page.on('pageerror', lambda err: errors.append(str(err)))
                                section = self._open_documents(page, origin, width)
                                self.assertEqual(page.locator('html').get_attribute('data-theme'), theme)
                                self._check_landscape_upload(page, section)
                                context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()
            self.assertEqual((external, writes, errors), ([], [], []))

    def _check_landscape_upload(self, page, section):
        upload = section.get_by_role('button', name='Upload document', exact=True)
        library = section.locator('#documents-upload')
        label = library.get_by_label('Document label', exact=True)
        attachment = library.locator('input[type=file]')
        label.fill('Keep this label')
        attachment.set_input_files({
            'name': 'synthetic-focus.txt', 'mimeType': 'text/plain', 'buffer': b'Local fixture',
        })
        page.locator('.skip-link').focus()
        for _ in range(60):
            page.keyboard.press('Tab')
            if upload.evaluate('el => el === document.activeElement'):
                break
        expect(upload).to_be_focused()
        for activate in (lambda: page.keyboard.press('Enter'), upload.click):
            activate()
            expect(library.get_by_label('Document type', exact=True)).to_be_focused()
            page.wait_for_timeout(700)  # Allow the normal smooth scroll to settle.
            bounds = library.evaluate("""library => {
              const top = document.querySelector('.app-topbar').getBoundingClientRect().bottom;
              const bottom = document.querySelector('.mobile-bottom-nav').getBoundingClientRect().top;
              const select = library.querySelector('select[data-upload-kind]');
              const style = getComputedStyle(select);
              const ring = style.outlineStyle === 'none' ? 0
                : parseFloat(style.outlineWidth) + parseFloat(style.outlineOffset);
              const clear = (el, pad = 0) => {
                const r = el.getBoundingClientRect();
                return r.top - pad >= top - 0.5 && r.bottom + pad <= bottom + 0.5 &&
                  el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
              };
              return {
                heading: clear(library.querySelector('.ledger-section-heading')),
                title: clear(library.querySelector('.ledger-section-heading h2')),
                refresh: clear(library.querySelector('.ledger-section-action button')),
                focus: document.activeElement === select && ring > 0 && clear(select, ring),
                fits: document.documentElement.scrollWidth <= innerWidth,
              };
            }""")
            self.assertTrue(all(bounds.values()), bounds)
            safety = page.locator('.persistent-safety')
            expect(safety).to_be_in_viewport()
            expect(safety).to_contain_text('Manual review only')
            expect(safety).to_contain_text('External submission OFF')
            expect(label).to_have_value('Keep this label')
            self.assertEqual(attachment.evaluate('el => el.files[0].name'), 'synthetic-focus.txt')
            expect(library.get_by_role('button', name='Store document', exact=True)).to_be_enabled()

    def test_reduced_motion_and_archive_warning_remain_intact(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-layout-motion-67-') as directory:
            root = Path(directory)
            store, server, thread, origin = self._serve_and_seed(root)
            external: list[str] = []
            page_errors: list[str] = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        for reduced in (True, False):
                            context = browser.new_context(
                                viewport={'width': 390, 'height': 844}, locale='en-US',
                                reduced_motion='reduce' if reduced else 'no-preference',
                            )
                            self._install_routes(context, origin, external)
                            page = context.new_page()
                            page.on('pageerror', lambda err: page_errors.append(str(err)))
                            section = self._open_documents(page, origin, 390)
                            page.evaluate("""() => {
                              window.__scrollBehavior = null;
                              const original = Element.prototype.scrollIntoView;
                              Element.prototype.scrollIntoView = function(options) {
                                window.__scrollBehavior = options?.behavior ?? null;
                                return original ? original.call(this, options) : undefined;
                              };
                            }""")
                            page.get_by_role('button', name='Upload document', exact=True).click()
                            page.wait_for_timeout(120)
                            section.locator('details.documents-tools-disclosure > summary').click()
                            page.wait_for_timeout(80)
                            motion = page.evaluate("""() => {
                              const tools = document.querySelector('.documents-tools-body');
                              return {
                                scrollBehavior: window.__scrollBehavior,
                                animationName: tools ? getComputedStyle(tools).animationName : null,
                              };
                            }""")
                            self.assertEqual(
                                motion['scrollBehavior'],
                                'auto' if reduced else 'smooth',
                            )
                            self.assertEqual(
                                motion['animationName'],
                                'none' if reduced else 'documents-tools-reveal',
                            )
                            context.close()

                        context = browser.new_context(
                            viewport={'width': 320, 'height': 800}, locale='en-US',
                        )
                        self._install_routes(context, origin, external, archive_error=True)
                        page = context.new_page()
                        page.on('pageerror', lambda err: page_errors.append(str(err)))
                        section = self._open_documents(page, origin, 320)
                        warning = section.locator('.documents-error-slot .error-state[role="alert"]')
                        warning.wait_for(state='visible')
                        self.assertIn('Could not load the document archive', warning.inner_text())
                        self.assertTrue(
                            section.get_by_role(
                                'button', name='Refresh document archive', exact=True,
                            ).is_visible(),
                        )
                        overflow = page.evaluate("""() => {
                          const section = document.querySelector('section#documents.documents-screen');
                          return section.scrollWidth > section.clientWidth + 1;
                        }""")
                        self.assertFalse(overflow, 'warning state overflowed Documents at 320px')
                        context.close()
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])


if __name__ == '__main__':
    unittest.main()
