"""Headless connected workspace export with a synthetic PDF font failure."""
import io
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from tests.integration import test_resume_workspace_language_379 as language_suite

ROOT = Path(__file__).resolve().parents[2]


class ResumeWorkspaceSpanishBrowserTests(language_suite.ResumeWorkspaceLanguageFixture):
    def test_spanish_reopen_independent_exports_on_pdf_font_failure(self):
        if not (ROOT / "apps/web/dist/index.html").is_file():
            self.skipTest("NOT_RUN: build web assets first")
        from playwright.sync_api import sync_playwright, expect
        import uvicorn
        from apps.api.main import create_app
        from fixtures.browser_ports import bound_browser_socket
        from services.documents.errors import PreparationError

        languages = {"source_language": "es-MX", "document_language": "es"}
        preview = self.client.post(self.path + "/preview", json=self.preview_body(**languages))
        self.assertEqual(preview.status_code, 200, preview.text)
        saved = self.client.put(self.path, json=self.save_body(preview.json(), "browser-es", **languages))
        self.assertEqual(saved.status_code, 200, saved.text)
        revision = saved.json()["workspace_revision"]
        self.assertEqual(revision["source_language"], "es-mx")
        self.assertEqual(revision["document_language"], "es")
        version = revision["version"]
        expected = saved.json()["workspace_revision"]["rendered_text"]
        self.assertIn("Administración de sistemas Linux.", expected)
        sock = bound_browser_socket()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        app = create_app(self.store, "http://127.0.0.1:1", self.root,
                         "redis://127.0.0.1:1/0", operation_mode="FIXTURE")
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    self.fail("local API did not start")
                time.sleep(.02)
            with patch("services.documents.render.render_pdf", side_effect=PreparationError(
                "DOCUMENT_UNSUPPORTED_GLYPH", "font cannot render text"
            )), sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(locale="es-MX", accept_downloads=True)
                external = []
                def local_only(route):
                    if not route.request.url.startswith(origin + "/"):
                        external.append(route.request.url)
                        route.abort()
                    else:
                        route.continue_()
                context.route("**/*", local_only)
                page = context.new_page()
                page.goto(origin)
                expect(page.locator("html")).to_have_attribute("lang", "es")
                page.get_by_label("Perfil activo", exact=True).select_option("fixture")
                page.get_by_role("navigation").get_by_role("button", name="Empleos", exact=False).click()
                page.locator(".job-card").filter(has_text=self.job["title"]).first.click()
                workspace = page.get_by_role("region", name="Resume workspace", exact=True)
                expect(workspace.get_by_text("Versión 1", exact=False)).to_be_visible()
                expect(workspace.get_by_text("Versiones guardadas", exact=True)).to_be_visible()
                expect(workspace.get_by_text("Idioma del documento", exact=False)).to_be_visible()
                expect(workspace.get_by_text("Idioma de origen", exact=False)).to_be_visible()
                expect(workspace.get_by_text(
                    "Se conserva el texto original de origen.", exact=False,
                )).to_be_visible()
                expect(workspace.locator(".documents-language-readback")).to_contain_text("es-mx")
                expect(workspace).not_to_contain_text("Saved versions")
                with page.expect_download() as download:
                    workspace.get_by_role("link", name="Descargar TXT", exact=True).click()
                self.assertEqual(Path(download.value.path()).read_text(encoding="utf-8"), expected)
                with page.expect_download() as download:
                    workspace.get_by_role("link", name="Descargar DOCX", exact=True).click()
                document = Document(io.BytesIO(Path(download.value.path()).read_bytes()))
                self.assertEqual([paragraph.text for paragraph in document.paragraphs], expected.splitlines())
                pdf = page.request.get(origin + f"{self.path}/versions/{version}/pdf")
                self.assertEqual(pdf.status, 500)
                self.assertEqual(pdf.json()["detail"]["code"], "DOCUMENT_UNSUPPORTED_GLYPH")
                self.assertFalse(external, external)
                context.close()
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
            self.assertFalse(thread.is_alive())
