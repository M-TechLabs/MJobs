"""Browser end-to-end acceptance for DocumentsScreen Spanish locale (MJ-REF-009, Refs #379)."""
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
from fixtures.browser_ports import bound_browser_socket
from packages.persistence.store import Store
from services.documents.uploads import save_resume
from tests.integration.test_spine import PROFILE

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipUnless(
    (ROOT / 'apps/web/dist/index.html').is_file(),
    'Build apps/web before browser acceptance',
)
class DocumentsLocaleBrowserTests(unittest.TestCase):
    def _serve_and_open(self, store, root, *, locale='en-US'):
        app = create_app(
            store, 'http://127.0.0.1:1', root, 'redis://127.0.0.1:1/0',
            operation_mode='PERSONAL',
        )
        sock = bound_browser_socket()
        origin = f'http://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='error'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                server.should_exit = True
                self.fail('Isolated documents locale API did not start')
            time.sleep(0.02)
        return origin, server, thread

    def _seed_store(self, root):
        store = Store(f"sqlite:///{(root / 'locale.db').as_posix()}")
        store.migrate()
        store.bind_workspace_mode('PERSONAL')
        profile = deepcopy(PROFILE)
        profile['name'] = 'Ana Íñiguez'
        profile['facts'][0] = {
            **profile['facts'][0],
            'text': 'Administración de sistemas Linux y 日本語',
        }
        store.save_profile(profile)
        save_resume(
            store, root, profile['id'], 'cv-es-unicode.txt', 'text/plain',
            'Ana Íñiguez — Administración de sistemas Linux y 日本語\n'.encode('utf-8'),
            document_kind='BASE_RESUME',
            label='Currículo base español — 東京',
        )
        return store

    def _open_documents_tab(self, page, origin, *, profile_id='fixture', nav_label='Documents'):
        page.goto(origin, wait_until='domcontentloaded')
        page.evaluate(f"localStorage.setItem('mjobs-profile', '{profile_id}')")
        page.reload(wait_until='domcontentloaded')
        page.get_by_role('button', name=nav_label, exact=True).click()
        return page.locator('section#documents.documents-screen')

    def _install_local_only_route(self, context, origin, external):
        def local_only(route):
            if urlsplit(route.request.url).netloc != urlsplit(origin).netloc:
                external.append(route.request.url)
                route.abort()
            else:
                route.continue_()

        context.route('**/*', local_only)

    def test_spanish_locale_switch_persists_across_reload_and_preserves_unicode_source(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-locale-switch-') as directory:
            root = Path(directory)
            store = self._seed_store(root)
            origin, server, thread = self._serve_and_open(store, root)
            external = []
            page_errors = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        context = browser.new_context(locale='en-US')
                        self._install_local_only_route(context, origin, external)
                        page = context.new_page()
                        page.on('pageerror', lambda err: page_errors.append(str(err)))

                        section = self._open_documents_tab(page, origin)
                        expect(section).to_have_attribute('aria-label', 'Documents screen')
                        expect(page.locator('html')).to_have_attribute('lang', 'en')
                        expect(
                            section.get_by_role('heading', name='Resumes and cover letters', exact=True),
                        ).to_be_visible()
                        expect(section).to_contain_text('Currículo base español — 東京')

                        selector = section.locator('select[aria-label="Language"]')
                        selector.select_option('es')

                        expect(section).to_have_attribute('aria-label', 'Pantalla de documentos')
                        expect(page.locator('html')).to_have_attribute('lang', 'es')
                        expect(
                            section.get_by_role(
                                'heading',
                                name='Currículos y cartas de presentación',
                                exact=True,
                            ),
                        ).to_be_visible()
                        expect(section.locator('.documents-scope-strip')).to_have_attribute(
                            'aria-label', 'Resumen del inventario de documentos',
                        )
                        expect(section.locator('.documents-scope-strip')).to_contain_text(
                            'Solo local · sin verificar hasta su revisión',
                        )
                        # Authoritative Unicode source label stays untouched.
                        expect(section).to_contain_text('Currículo base español — 東京')
                        self.assertEqual(
                            page.evaluate("localStorage.getItem('mjobs.ui.locale')"),
                            'es',
                        )

                        # Full reload keeps Spanish UI and <html lang="es">.
                        page.reload(wait_until='domcontentloaded')
                        page.get_by_role('button', name='Documentos', exact=True).click()
                        section = page.locator('section#documents.documents-screen')
                        expect(page.locator('html')).to_have_attribute('lang', 'es')
                        expect(
                            section.get_by_role(
                                'heading',
                                name='Currículos y cartas de presentación',
                                exact=True,
                            ),
                        ).to_be_visible()
                        expect(section.locator('select[aria-label="Idioma"]')).to_have_value('es')
                        expect(section).to_contain_text('Currículo base español — 東京')

                        # Switching back to English restores English chrome without altering data.
                        section.locator('select[aria-label="Idioma"]').select_option('en')
                        expect(page.locator('html')).to_have_attribute('lang', 'en')
                        expect(
                            section.get_by_role('heading', name='Resumes and cover letters', exact=True),
                        ).to_be_visible()
                        expect(section).to_contain_text('Currículo base español — 東京')
                        self.assertEqual(
                            page.evaluate("localStorage.getItem('mjobs.ui.locale')"),
                            'en',
                        )
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                thread.join(timeout=5)
                store.engine.dispose()
            self.assertEqual(external, [])
            self.assertEqual(page_errors, [])

    def test_browser_language_initializes_spanish_and_unsupported_locale_falls_back_to_english(self):
        with tempfile.TemporaryDirectory(prefix='mjobs-locale-fallback-') as directory:
            root = Path(directory)
            store = self._seed_store(root)
            origin, server, thread = self._serve_and_open(store, root)
            external = []
            page_errors = []
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(headless=True)
                    try:
                        # es-MX browser locale with empty localStorage -> Spanish
                        es_context = browser.new_context(locale='es-MX')
                        self._install_local_only_route(es_context, origin, external)
                        es_page = es_context.new_page()
                        es_page.on('pageerror', lambda err: page_errors.append(str(err)))
                        es_section = self._open_documents_tab(es_page, origin, nav_label='Documentos')
                        expect(es_page.locator('html')).to_have_attribute('lang', 'es')
                        expect(
                            es_section.get_by_role(
                                'heading',
                                name='Currículos y cartas de presentación',
                                exact=True,
                            ),
                        ).to_be_visible()
                        self.assertEqual(
                            es_page.evaluate("localStorage.getItem('mjobs.ui.locale')"),
                            'es',
                        )
                        es_context.close()

                        # Unsupported fr-CA browser locale with empty localStorage -> English fallback
                        fr_context = browser.new_context(locale='fr-CA')
                        self._install_local_only_route(fr_context, origin, external)
                        fr_page = fr_context.new_page()
                        fr_page.on('pageerror', lambda err: page_errors.append(str(err)))
                        fr_section = self._open_documents_tab(fr_page, origin)
                        expect(fr_page.locator('html')).to_have_attribute('lang', 'en')
                        expect(
                            fr_section.get_by_role(
                                'heading',
                                name='Resumes and cover letters',
                                exact=True,
                            ),
                        ).to_be_visible()
                        self.assertEqual(
                            fr_page.evaluate("localStorage.getItem('mjobs.ui.locale')"),
                            'en',
                        )
                        fr_context.close()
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
