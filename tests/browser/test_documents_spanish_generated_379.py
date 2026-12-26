"""Browser witness: Spanish UI reaches a generated Spanish-tagged version and
redownloads its unchanged bytes after reload (MJ-REF-009, Refs #379).

The generated content is tagged and preserves the original Spanish source; it
does not claim machine translation or translated generation.
"""
from copy import deepcopy
import hashlib
from io import BytesIO
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright
from pypdf import PdfReader
import uvicorn

from apps.api.main import create_app
from fixtures.browser_ports import bound_browser_socket, run_owned_browser_server
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


ROOT = Path(__file__).resolve().parents[2]
SPANISH_FACT = "Python; administración de sistemas Linux"


@unittest.skipUnless(
    (ROOT / "apps/web/dist/index.html").is_file(),
    "Build apps/web before browser acceptance",
)
class GeneratedSpanishDocumentBrowserTests(unittest.TestCase):
    def test_spanish_ui_navigates_to_generated_spanish_version_and_redownloads_unchanged_bytes_after_reload(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-spanish-generated-") as directory:
            root = Path(directory)
            store = Store(f"sqlite:///{(root / 'spanish-generated.db').as_posix()}")
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                profile = deepcopy(PROFILE)
                profile["name"] = "Ana Íñiguez"
                profile["facts"][0] = {
                    **profile["facts"][0],
                    "text": SPANISH_FACT,
                }
                store.save_profile(profile)
                original_profile = store.profile("fixture")

                with fixture_server() as fixture_origin:
                    discover(store, fixture_origin, "fixture")
                    verify_discovered_jobs(store)
                    job = next(
                        row for row in store.jobs("fixture")
                        if row.get("requisition") == "B"
                    )
                    environment = {
                        "MJOBS_DATABASE_URL": store.url,
                        "MJOBS_OUTPUT_DIR": str(root),
                        "MJOBS_MOCK_ORIGIN": fixture_origin,
                        "MJOBS_OPERATION_MODE": "FIXTURE",
                        "MJOBS_NOTIFICATIONS_ENABLED": "0",
                    }
                    with patch.dict(os.environ, environment):
                        api_app = create_app(
                            store, fixture_origin, root, "redis://127.0.0.1:1/0",
                            operation_mode="FIXTURE",
                        )
                        with TestClient(api_app) as client:
                            prepared = client.post("/applications", json={
                                "profile_id": "fixture",
                                "job_id": job["id"],
                                "request_id": "browser-spanish-generated-379",
                                "source_language": "es-MX",
                                "document_language": "es",
                            })
                            self.assertEqual(prepared.status_code, 202, prepared.text)
                            payload = prepared.json()
                            application_id = payload["application_id"]
                            operation_id = payload["operation_id"]
                            operation = client.get(
                                f"/operations/{operation_id}",
                            ).json()
                            self.assertEqual(
                                operation["params"]["source_language"], "es-mx",
                            )
                            self.assertEqual(
                                operation["params"]["document_language"], "es",
                            )
                            result = execute_operation(operation_id)
                            self.assertEqual(result["status"], "COMPLETED", result)

                            application = client.get(
                                f"/profiles/fixture/applications/{application_id}",
                            ).json()
                            history_response = client.get(
                                f"/profiles/fixture/applications/{application_id}/documents",
                            )
                            self.assertEqual(
                                history_response.status_code, 200,
                                history_response.text,
                            )
                            current_rows = sorted(
                                (
                                    row for row in history_response.json()["documents"]
                                    if row["version"] == application["document_version"]
                                ),
                                key=lambda row: row["kind"],
                            )
                            self.assertEqual(
                                {row["kind"] for row in current_rows},
                                {"resume", "cover-letter"},
                            )

                        self.assertEqual(store.profile("fixture"), original_profile)
                        for row in current_rows:
                            with self.subTest(kind=row["kind"]):
                                context = row["generation_context"]
                                self.assertEqual(context["source_language"], "es-mx")
                                self.assertEqual(context["document_language"], "es")
                                self.assertEqual(row["missing_fact_ids"], [])
                                self.assertIsNone(row.get("preview_error"))
                                self.assertIsNone(row.get("avoid_list_error"))
                                self.assertIn(
                                    SPANISH_FACT,
                                    [fact["text"] for fact in row["facts_used"]],
                                )
                                self.assertIn(
                                    "fictional-test-profile",
                                    [fact["source"] for fact in row["facts_used"]],
                                )

                        app = create_app(
                            store, fixture_origin, root, "redis://127.0.0.1:1/0",
                            operation_mode="FIXTURE",
                        )
                        sock = bound_browser_socket()
                        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
                        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
                        thread = threading.Thread(
                            target=run_owned_browser_server,
                            args=(server,),
                            kwargs={"sockets": [sock]},
                            daemon=True,
                        )
                        thread.start()
                        try:
                            deadline = time.monotonic() + 10
                            while not server.started:
                                if not thread.is_alive() or time.monotonic() > deadline:
                                    self.fail(
                                        "Isolated Spanish document browser API did not start"
                                    )
                                time.sleep(0.02)
                            external = []
                            page_errors = []
                            downloads = {}
                            with sync_playwright() as playwright:
                                browser = playwright.chromium.launch(headless=True)
                                try:
                                    context = browser.new_context(
                                        locale="es-MX",
                                        accept_downloads=True,
                                    )

                                    def local_only(route):
                                        if (urlsplit(route.request.url).netloc
                                                != urlsplit(origin).netloc):
                                            external.append(route.request.url)
                                            route.abort()
                                        else:
                                            route.continue_()

                                    context.route("**/*", local_only)
                                    page = context.new_page()
                                    page.on(
                                        "pageerror",
                                        lambda error: page_errors.append(str(error)),
                                    )
                                    page.goto(origin, wait_until="domcontentloaded")
                                    page.evaluate(
                                        "localStorage.setItem('mjobs-profile','fixture')"
                                    )
                                    page.reload(wait_until="domcontentloaded")
                                    expect(page.locator("html")).to_have_attribute(
                                        "lang", "es",
                                    )
                                    self.assertEqual(
                                        page.evaluate(
                                            "localStorage.getItem('mjobs.ui.locale')"
                                        ),
                                        "es",
                                    )
                                    page.get_by_role(
                                        "button", name="Documentos", exact=True,
                                    ).click()
                                    section = page.locator(
                                        "section#documents.documents-screen"
                                    )
                                    expect(section).to_have_attribute(
                                        "aria-label", "Pantalla de documentos",
                                    )
                                    expect(section.get_by_role(
                                        "heading",
                                        name="Currículos y cartas de presentación",
                                        exact=True,
                                    )).to_be_visible()
                                    library = section.get_by_role(
                                        "region", name="Biblioteca de documentos",
                                        exact=True,
                                    )
                                    expect(library.get_by_text(
                                        "Documentos de solicitud generados",
                                        exact=True,
                                    )).to_be_visible()

                                    for row in current_rows:
                                        with self.subTest(kind=row["kind"]):
                                            region = library.get_by_role(
                                                "region",
                                                name=(
                                                    f"{row['kind']} version "
                                                    f"{row['version']}"
                                                ),
                                                exact=True,
                                            )
                                            expect(region).to_be_visible()
                                            expect(region).to_contain_text(SPANISH_FACT)
                                            region.get_by_text(
                                                "Detalles de generación y hechos",
                                                exact=True,
                                            ).click()
                                            expect(region).to_contain_text(
                                                "fictional-test-profile",
                                            )
                                            for file_format in ("pdf", "docx", "txt"):
                                                link = region.get_by_role(
                                                    "link",
                                                    name=(
                                                        f"Descargar "
                                                        f"{file_format.upper()}"
                                                    ),
                                                    exact=True,
                                                )
                                                self.assertIn(
                                                    f"/profiles/fixture/documents/"
                                                    f"{row['id']}/{file_format}",
                                                    link.get_attribute("href"),
                                                )
                                                with page.expect_download() as event:
                                                    link.click()
                                                data = Path(
                                                    event.value.path()
                                                ).read_bytes()
                                                self.assertEqual(
                                                    hashlib.sha256(data).hexdigest(),
                                                    row["sha256"][file_format],
                                                )
                                                downloads[
                                                    (row["kind"], file_format)
                                                ] = data

                                            text = downloads[
                                                (row["kind"], "txt")
                                            ].decode("utf-8").strip()
                                            self.assertIn(SPANISH_FACT, text)
                                            self.assertNotIn(
                                                "administracion de sistemas Linux",
                                                text,
                                            )
                                            self.assertEqual(
                                                text, row["preview_text"].strip(),
                                            )
                                            docx = Document(BytesIO(downloads[
                                                (row["kind"], "docx")
                                            ]))
                                            docx_text = "\n".join(
                                                paragraph.text
                                                for paragraph in docx.paragraphs
                                            )
                                            self.assertEqual(docx_text, text)
                                            self.assertTrue(docx.paragraphs)
                                            for paragraph in docx.paragraphs:
                                                for run in paragraph.runs:
                                                    language = run._element.rPr.find(
                                                        qn("w:lang")
                                                    )
                                                    self.assertIsNotNone(language)
                                                    self.assertEqual(
                                                        language.get(qn("w:val")),
                                                        "es",
                                                    )
                                            pdf = PdfReader(BytesIO(downloads[
                                                (row["kind"], "pdf")
                                            ]))
                                            self.assertEqual(
                                                str(pdf.trailer["/Root"]["/Lang"]),
                                                "es",
                                            )
                                            pdf_text = "\n".join(
                                                page_item.extract_text() or ""
                                                for page_item in pdf.pages
                                            ).strip()
                                            self.assertEqual(
                                                text.split(), pdf_text.split(),
                                            )

                                    page.reload(wait_until="domcontentloaded")
                                    expect(page.locator("html")).to_have_attribute(
                                        "lang", "es",
                                    )
                                    self.assertEqual(
                                        page.evaluate(
                                            "localStorage.getItem('mjobs.ui.locale')"
                                        ),
                                        "es",
                                    )
                                    page.get_by_role(
                                        "button", name="Documentos", exact=True,
                                    ).click()
                                    section = page.locator(
                                        "section#documents.documents-screen"
                                    )
                                    expect(section).to_have_attribute(
                                        "aria-label", "Pantalla de documentos",
                                    )
                                    library = section.get_by_role(
                                        "region", name="Biblioteca de documentos",
                                        exact=True,
                                    )
                                    expect(library.get_by_text(
                                        "Documentos de solicitud generados",
                                        exact=True,
                                    )).to_be_visible()

                                    reloaded_history = context.request.get(
                                        f"{origin}/profiles/fixture/applications/"
                                        f"{application_id}/documents",
                                    )
                                    self.assertEqual(
                                        reloaded_history.status, 200,
                                        reloaded_history.text(),
                                    )
                                    reloaded_rows = sorted(
                                        (
                                            row for row in reloaded_history.json()[
                                                "documents"
                                            ]
                                            if row["version"]
                                            == application["document_version"]
                                        ),
                                        key=lambda row: row["kind"],
                                    )
                                    self.assertEqual(
                                        [
                                            (
                                                row["id"], row["version"],
                                                row["generation_context"][
                                                    "source_language"
                                                ],
                                                row["generation_context"][
                                                    "document_language"
                                                ],
                                                row["sha256"],
                                            )
                                            for row in reloaded_rows
                                        ],
                                        [
                                            (
                                                row["id"], row["version"],
                                                "es-mx", "es", row["sha256"],
                                            )
                                            for row in current_rows
                                        ],
                                    )
                                    reloaded_profile = context.request.get(
                                        f"{origin}/profiles/fixture",
                                    )
                                    self.assertEqual(
                                        reloaded_profile.status, 200,
                                        reloaded_profile.text(),
                                    )
                                    self.assertIn(
                                        SPANISH_FACT,
                                        [
                                            fact.get("text", "")
                                            for fact in reloaded_profile.json().get(
                                                "facts", []
                                            )
                                        ],
                                    )

                                    for row in current_rows:
                                        with self.subTest(
                                            reload_kind=row["kind"],
                                        ):
                                            region = library.get_by_role(
                                                "region",
                                                name=(
                                                    f"{row['kind']} version "
                                                    f"{row['version']}"
                                                ),
                                                exact=True,
                                            )
                                            expect(region).to_be_visible()
                                            for file_format in ("pdf", "docx", "txt"):
                                                link = region.get_by_role(
                                                    "link",
                                                    name=(
                                                        f"Descargar "
                                                        f"{file_format.upper()}"
                                                    ),
                                                    exact=True,
                                                )
                                                expect(link).to_be_visible()
                                                with page.expect_download() as event:
                                                    link.click()
                                                data = Path(
                                                    event.value.path()
                                                ).read_bytes()
                                                self.assertEqual(
                                                    data,
                                                    downloads[
                                                        (row["kind"], file_format)
                                                    ],
                                                )
                                                self.assertEqual(
                                                    hashlib.sha256(data).hexdigest(),
                                                    row["sha256"][file_format],
                                                )
                                finally:
                                    browser.close()
                            self.assertEqual(external, [])
                            self.assertEqual(page_errors, [])
                        finally:
                            server.should_exit = True
                            thread.join(timeout=10)
                            sock.close()
                            self.assertFalse(thread.is_alive())
            finally:
                store.engine.dispose()


if __name__ == "__main__":
    unittest.main()
