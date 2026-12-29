"""End-to-end non-English document preparation and language persistence."""
from copy import deepcopy
import hashlib
import os
import tempfile
import unicodedata
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.oxml.ns import qn
from fastapi.testclient import TestClient
from fixtures.mock_server import fixture_server
from pypdf import PdfReader
from sqlalchemy import select

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store, identity
from services.discovery.pipeline import discover
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


class DocumentLanguageEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-document-language-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'language.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        fixture_context = fixture_server()
        self.origin = fixture_context.__enter__()
        self.addCleanup(fixture_context.__exit__, None, None, None)
        profile = deepcopy(PROFILE)
        profile["facts"][0] = {
            **profile["facts"][0],
            "text": "Python; administración de sistemas Linux",
        }
        self.store.save_profile(profile)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        self.job_id = next(
            row["id"] for row in self.store.jobs("fixture")
            if row.get("requisition") == "B"
        )
        self.application_id = identity(self.job_id, "fixture")
        with self.store.engine.begin() as connection:
            self.route_id = connection.execute(
                select(m.routes.c.id).where(m.routes.c.job_id == self.job_id)
                .order_by(m.routes.c.id),
            ).scalar_one()
        environment = {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        }
        self.environment = patch.dict(os.environ, environment)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def prepare_request(self, request_id, **overrides):
        payload = {
            "profile_id": "fixture",
            "job_id": self.job_id,
            "request_id": request_id,
            **overrides,
        }
        return self.client.post("/applications", json=payload)

    def documents(self):
        response = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["documents"]

    def assert_spanish_artifacts(self, rows, expected_document_language="es", client=None):
        client = self.client if client is None else client
        for row in rows:
            with self.subTest(kind=row["kind"], version=row["version"]):
                context = row["generation_context"]
                self.assertEqual(context["source_language"], "es-mx")
                self.assertEqual(context["document_language"], expected_document_language)
                outputs = {}
                for file_format in ("txt", "docx", "pdf"):
                    response = client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(
                        hashlib.sha256(response.content).hexdigest(),
                        row["sha256"][file_format],
                    )
                    outputs[file_format] = response.content
                text = outputs["txt"].decode("utf-8").strip()
                self.assertIn("administración de sistemas Linux", text)
                self.assertNotIn("administracion de sistemas Linux", text)
                docx = Document(BytesIO(outputs["docx"]))
                docx_text = "\n".join(paragraph.text for paragraph in docx.paragraphs)
                self.assertEqual(text, docx_text)
                self.assertTrue(docx.paragraphs)
                for paragraph in docx.paragraphs:
                    for run in paragraph.runs:
                        language = run._element.rPr.find(qn("w:lang"))
                        self.assertIsNotNone(language)
                        self.assertEqual(language.get(qn("w:val")), expected_document_language)
                pdf = PdfReader(BytesIO(outputs["pdf"]))
                self.assertEqual(
                    str(pdf.trailer["/Root"]["/Lang"]), expected_document_language,
                )
                pdf_text = "\n".join(
                    page.extract_text() or "" for page in pdf.pages
                ).strip()
                self.assertEqual(text.split(), pdf_text.split())

    def test_spanish_document_path_survives_api_worker_and_artifact_readback(self):
        response = self.prepare_request(
            "spanish-document-path",
            source_language="es-MX", document_language="es",
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation_id = response.json()["operation_id"]
        operation = self.client.get(f"/operations/{operation_id}").json()
        self.assertEqual(operation["params"]["source_language"], "es-mx")
        self.assertEqual(operation["params"]["document_language"], "es")
        result = execute_operation(operation_id)
        self.assertEqual(result["status"], "COMPLETED", result)
        rows = self.documents()
        self.assertEqual({row["kind"] for row in rows}, {"resume", "cover-letter"})
        self.assert_spanish_artifacts(rows)

    def test_page_fit_preview_and_apply_preserve_spanish_application_languages(self):
        response = self.prepare_request(
            "spanish-page-fit-base",
            source_language="es-MX", document_language="es",
        )
        self.assertEqual(response.status_code, 202, response.text)
        result = execute_operation(response.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        base_version = self.documents()[0]["version"]

        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job_id}/resume-page-fit-previews",
            json={"target_pdf_pages": 1},
        )
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertEqual(
            preview["generation_context"]["source_language"], "es-mx",
        )
        self.assertEqual(
            preview["generation_context"]["document_language"], "es",
        )
        preview_pdf = self.client.get(preview["preview_pdf_url"])
        self.assertEqual(preview_pdf.status_code, 200, preview_pdf.text)
        self.assertEqual(preview_pdf.headers.get("content-language"), "es")
        self.assertEqual(
            str(PdfReader(BytesIO(preview_pdf.content)).trailer["/Root"]["/Lang"]),
            "es",
        )

        generate_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job_id}/resume-page-fit-previews/"
            f"{preview['preview_id']}/generate",
            json={"reviewed": True},
        )
        self.assertEqual(generate_response.status_code, 200, generate_response.text)
        generated = generate_response.json()
        self.assertEqual(generated["source_language"], "es-mx")
        self.assertEqual(generated["document_language"], "es")
        application = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}",
        ).json()
        self.assertGreater(application["document_version"], base_version)
        current_rows = [
            row for row in self.documents()
            if row["version"] == application["document_version"]
        ]
        self.assertEqual({row["kind"] for row in current_rows}, {"resume", "cover-letter"})
        self.assert_spanish_artifacts(current_rows)

    def test_page_fit_preview_preserves_mixed_normalization_source_text(self):
        mixed_name = "Ana " + unicodedata.normalize("NFD", "Íñiguez")
        mixed_fact = (
            "Python; Administraci" + unicodedata.normalize("NFD", "ón")
            + " de sistemas Linux; " + unicodedata.normalize("NFD", "Ñandú")
            + " y " + unicodedata.normalize("NFC", "Compañía")
        )
        self.assertFalse(unicodedata.is_normalized("NFC", mixed_fact))
        self.assertFalse(unicodedata.is_normalized("NFD", mixed_fact))
        profile = deepcopy(PROFILE)
        profile["name"] = mixed_name
        profile["facts"][0] = {**profile["facts"][0], "text": mixed_fact}
        self.store.save_profile(profile)

        preview_response = self.client.post(
            f"/profiles/fixture/jobs/{self.job_id}/resume-page-fit-previews",
            json={
                "target_pdf_pages": 1,
                "source_language": "es-MX",
                "document_language": "es",
            },
        )
        self.assertEqual(
            preview_response.status_code, 200, preview_response.text,
        )
        preview = preview_response.json()
        self.assertEqual(
            preview["generation_context"]["source_language"], "es-mx",
        )
        self.assertEqual(
            preview["generation_context"]["document_language"], "es",
        )
        preview_pdf = self.client.get(preview["preview_pdf_url"])
        self.assertEqual(preview_pdf.status_code, 200, preview_pdf.text)
        self.assertEqual(preview_pdf.headers.get("content-language"), "es")
        reader = PdfReader(BytesIO(preview_pdf.content))
        self.assertEqual(str(reader.trailer["/Root"]["/Lang"]), "es")
        pdf_text = " ".join(
            page.extract_text() or "" for page in reader.pages
        )
        pdf_tokens = pdf_text.split()
        for token in mixed_name.split() + mixed_fact.split():
            self.assertIn(token, pdf_tokens)
        self.assertNotIn(
            unicodedata.normalize("NFC", mixed_fact).replace(" ", ""),
            pdf_text.replace(" ", "").replace("\n", ""),
        )

    def test_page_fit_preview_redownload_and_regenerate_keep_selected_language(self):
        mixed_name = "Ana " + unicodedata.normalize("NFD", "Íñiguez")
        mixed_fact = (
            "Python; Administraci" + unicodedata.normalize("NFD", "ón")
            + " de sistemas Linux; " + unicodedata.normalize("NFD", "Ñandú")
            + " y " + unicodedata.normalize("NFC", "Compañía")
        )
        profile = deepcopy(PROFILE)
        profile["name"] = mixed_name
        profile["facts"][0] = {**profile["facts"][0], "text": mixed_fact}
        self.store.save_profile(profile)
        url = f"/profiles/fixture/jobs/{self.job_id}/resume-page-fit-previews"

        spanish = self.client.post(url, json={
            "target_pdf_pages": 1,
            "source_language": "es-MX",
            "document_language": "es",
        })
        self.assertEqual(spanish.status_code, 200, spanish.text)
        spanish_preview = spanish.json()
        first_pdf = self.client.get(spanish_preview["preview_pdf_url"])
        self.assertEqual(first_pdf.status_code, 200, first_pdf.text)
        self.assertEqual(first_pdf.headers.get("content-language"), "es")

        french = self.client.post(url, json={
            "target_pdf_pages": 1,
            "source_language": "fr",
            "document_language": "fr",
        })
        self.assertEqual(french.status_code, 200, french.text)
        french_preview = french.json()
        french_pdf = self.client.get(french_preview["preview_pdf_url"])
        self.assertEqual(french_pdf.status_code, 200, french_pdf.text)
        self.assertEqual(french_pdf.headers.get("content-language"), "fr")

        redownload = self.client.get(spanish_preview["preview_pdf_url"])
        self.assertEqual(redownload.status_code, 200, redownload.text)
        self.assertEqual(redownload.headers.get("content-language"), "es")
        self.assertEqual(redownload.content, first_pdf.content)
        reader = PdfReader(BytesIO(redownload.content))
        self.assertEqual(str(reader.trailer["/Root"]["/Lang"]), "es")
        pdf_tokens = " ".join(
            page.extract_text() or "" for page in reader.pages
        ).split()
        for token in mixed_name.split() + mixed_fact.split():
            self.assertIn(token, pdf_tokens)

        generated = self.client.post(
            f"{url}/{spanish_preview['preview_id']}/generate",
            json={"reviewed": True},
        )
        self.assertEqual(generated.status_code, 200, generated.text)
        payload = generated.json()
        self.assertEqual(payload["source_language"], "es-mx")
        self.assertEqual(payload["document_language"], "es")
        docs = self.documents()
        current_version = max(row["version"] for row in docs)
        current = [row for row in docs if row["version"] == current_version]
        self.assertEqual({row["kind"] for row in current}, {"resume", "cover-letter"})
        for row in current:
            for file_format in ("txt", "docx", "pdf"):
                download = self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/{file_format}",
                )
                self.assertEqual(download.status_code, 200, download.text)
                self.assertEqual(download.headers.get("content-language"), "es")
            self.assertIn(
                mixed_fact,
                self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/txt",
                ).text,
            )
        french_again = self.client.get(french_preview["preview_pdf_url"])
        self.assertEqual(french_again.status_code, 200, french_again.text)
        self.assertEqual(french_again.headers.get("content-language"), "fr")

    def test_omitted_document_language_falls_back_and_invalid_tags_are_rejected(self):
        response = self.prepare_request(
            "spanish-fallback-path", source_language="es-MX",
        )
        self.assertEqual(response.status_code, 202, response.text)
        operation = self.client.get(
            f"/operations/{response.json()['operation_id']}",
        ).json()
        self.assertEqual(operation["params"]["source_language"], "es-mx")
        self.assertEqual(operation["params"]["document_language"], "es-mx")

        for field, value in (
            ("source_language", "English"),
            ("source_language", "en_US"),
            ("source_language", ""),
            ("document_language", "es_ES"),
            ("document_language", "e"),
        ):
            with self.subTest(field=field, value=value):
                invalid = self.prepare_request(
                    f"invalid-language-{field}-{len(value)}",
                    **{field: value},
                )
                self.assertEqual(invalid.status_code, 422, invalid.text)

    def test_reprepare_preserves_declared_languages_and_spanish_artifacts(self):
        response = self.prepare_request(
            "spanish-reprepare-source",
            source_language="es-MX", document_language="es",
        )
        self.assertEqual(response.status_code, 202, response.text)
        result = execute_operation(response.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        first_version = self.documents()[0]["version"]
        application = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}",
        ).json()
        profile = deepcopy(self.store.profile("fixture"))
        profile["name"] = "Ana Ejemplo"
        self.store.save_profile(profile)
        latest_profile = self.store.profile("fixture")
        reprepared = self.client.post(
            f"/profiles/fixture/applications/{self.application_id}/reprepare",
            json={
                "expected_document_version": application["document_version"],
                "expected_application_profile_version": application["profile_version"],
                "expected_profile_version": latest_profile["version"],
                "expected_state": application["state"],
            },
        )
        self.assertEqual(reprepared.status_code, 200, reprepared.text)
        current_version = reprepared.json()["document_version"]
        self.assertGreater(current_version, first_version)
        current_rows = [
            row for row in self.documents() if row["version"] == current_version
        ]
        self.assertEqual({row["kind"] for row in current_rows}, {"resume", "cover-letter"})
        self.assert_spanish_artifacts(current_rows)
        with self.store.engine.connect() as connection:
            events = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == self.application_id,
                m.audit.c.action == "DOCUMENTS_PREPARED",
            ).order_by(m.audit.c.id.desc())).mappings().all()
        event = next(
            row for row in events
            if row["payload"].get("document_version") == current_version
        )
        self.assertIsNotNone(event)
        saved_config = event["payload"]["preparation_config"]
        self.assertEqual(saved_config["source_language"], "es-mx")
        self.assertEqual(saved_config["document_language"], "es")

    def test_selected_language_survives_resume_export_and_reopen(self):
        response = self.prepare_request(
            "spanish-reopen-resume-export",
            source_language="es-MX", document_language="es",
        )
        self.assertEqual(response.status_code, 202, response.text)
        result = execute_operation(response.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        before = self.documents()
        resume_before = next(row for row in before if row["kind"] == "resume")
        self.assertEqual(resume_before["generation_context"]["source_language"], "es-mx")
        self.assertEqual(resume_before["generation_context"]["document_language"], "es")

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_client = TestClient(create_app(
            reopened_store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(reopened_client.close)

        reopened = reopened_client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        reopened_rows = reopened.json()["documents"]
        self.assertEqual(
            [(row["id"], row["kind"], row["version"], row["sha256"]) for row in reopened_rows],
            [(row["id"], row["kind"], row["version"], row["sha256"]) for row in before],
        )
        resume_after = next(row for row in reopened_rows if row["kind"] == "resume")
        self.assertEqual(resume_after["id"], resume_before["id"])
        self.assertEqual(resume_after["generation_context"], resume_before["generation_context"])
        self.assert_spanish_artifacts([resume_after], client=reopened_client)

    def test_mixed_normalization_source_text_and_explicit_tags_survive_export_reopen(self):
        mixed_name = "Ana " + unicodedata.normalize("NFD", "Íñiguez")
        mixed_fact = (
            "Python; Administraci" + unicodedata.normalize("NFD", "ón")
            + " de sistemas Linux; " + unicodedata.normalize("NFD", "Ñandú")
            + " y " + unicodedata.normalize("NFC", "Compañía")
        )
        self.assertFalse(unicodedata.is_normalized("NFC", mixed_fact))
        self.assertFalse(unicodedata.is_normalized("NFD", mixed_fact))
        profile = deepcopy(PROFILE)
        profile["name"] = mixed_name
        profile["facts"][0] = {**profile["facts"][0], "text": mixed_fact}
        self.store.save_profile(profile)

        response = self.prepare_request(
            "mixed-normalization-reopen-export",
            source_language="es-MX", document_language="es",
        )
        self.assertEqual(response.status_code, 202, response.text)
        result = execute_operation(response.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        before = self.documents()
        self.assertEqual({row["kind"] for row in before}, {"resume", "cover-letter"})
        outputs_before = {}
        for row in before:
            with self.subTest(kind=row["kind"]):
                context = row["generation_context"]
                self.assertEqual(context["source_language"], "es-mx")
                self.assertEqual(context["document_language"], "es")
                self.assertIn(mixed_fact, row["preview_text"])
                self.assertIn(mixed_name, row["preview_text"])
                for file_format in ("txt", "docx", "pdf"):
                    downloaded = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assertEqual(downloaded.status_code, 200, downloaded.text)
                    outputs_before[(row["id"], file_format)] = downloaded.content
                    self.assertEqual(
                        hashlib.sha256(downloaded.content).hexdigest(),
                        row["sha256"][file_format],
                    )
                text = outputs_before[(row["id"], "txt")].decode("utf-8")
                self.assertIn(mixed_fact, text)
                self.assertIn(mixed_name, text)
                self.assertNotIn(unicodedata.normalize("NFC", mixed_fact), text)
                docx = Document(BytesIO(outputs_before[(row["id"], "docx")]))
                docx_text = "\n".join(paragraph.text for paragraph in docx.paragraphs)
                self.assertEqual(text.rstrip("\n"), docx_text)
                self.assertIn(mixed_fact, docx_text)
                self.assertIn(mixed_name, docx_text)
                for paragraph in docx.paragraphs:
                    for run in paragraph.runs:
                        language = run._element.rPr.find(qn("w:lang"))
                        self.assertIsNotNone(language)
                        self.assertEqual(language.get(qn("w:val")), "es")
                pdf = PdfReader(BytesIO(outputs_before[(row["id"], "pdf")]))
                self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), "es")
                pdf_text = " ".join(page.extract_text() or "" for page in pdf.pages)
                self.assertEqual(text.split(), pdf_text.split())

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_client = TestClient(create_app(
            reopened_store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(reopened_client.close)
        reopened = reopened_client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        )
        self.assertEqual(reopened.status_code, 200, reopened.text)
        reopened_rows = reopened.json()["documents"]
        self.assertEqual(
            [(row["id"], row["kind"], row["version"], row["sha256"]) for row in reopened_rows],
            [(row["id"], row["kind"], row["version"], row["sha256"]) for row in before],
        )
        for row in reopened_rows:
            with self.subTest(reopened_kind=row["kind"]):
                context = row["generation_context"]
                self.assertEqual(context["source_language"], "es-mx")
                self.assertEqual(context["document_language"], "es")
                self.assertIn(mixed_fact, row["preview_text"])
                self.assertIn(mixed_name, row["preview_text"])
                for file_format in ("txt", "docx", "pdf"):
                    downloaded = reopened_client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assertEqual(downloaded.status_code, 200, downloaded.text)
                    self.assertEqual(
                        downloaded.content,
                        outputs_before[(row["id"], file_format)],
                    )
                text = outputs_before[(row["id"], "txt")].decode("utf-8")
                self.assertIn(mixed_fact, text)
                self.assertIn(mixed_name, text)
                docx = Document(BytesIO(outputs_before[(row["id"], "docx")]))
                self.assertIn(
                    mixed_fact,
                    "\n".join(paragraph.text for paragraph in docx.paragraphs),
                )
                pdf = PdfReader(BytesIO(outputs_before[(row["id"], "pdf")]))
                self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), "es")
                pdf_text = " ".join(page.extract_text() or "" for page in pdf.pages)
                self.assertEqual(text.split(), pdf_text.split())

    def test_page_fit_explicit_output_locale_survives_reopened_regeneration_after_profile_locale_change(self):
        mixed_name = "Ana " + unicodedata.normalize("NFD", "Íñiguez")
        mixed_fact = (
            "Python; Administraci" + unicodedata.normalize("NFD", "ón")
            + " de sistemas Linux; " + unicodedata.normalize("NFD", "Ñandú")
            + " y " + unicodedata.normalize("NFC", "Compañía")
        )
        profile = deepcopy(PROFILE)
        profile["name"] = mixed_name
        profile["facts"][0] = {**profile["facts"][0], "text": mixed_fact}
        self.store.save_profile(profile)
        base = self.prepare_request(
            "page-fit-locale-base", source_language="es-MX",
            document_language="es",
        )
        self.assertEqual(base.status_code, 202, base.text)
        self.assertEqual(
            execute_operation(base.json()["operation_id"])["status"],
            "COMPLETED",
        )
        url = f"/profiles/fixture/jobs/{self.job_id}/resume-page-fit-previews"
        preview_response = self.client.post(url, json={
            "target_pdf_pages": 1,
            "document_language": "EN",
        })
        self.assertEqual(preview_response.status_code, 200, preview_response.text)
        preview = preview_response.json()
        self.assertEqual(preview["generation_context"]["source_language"], "es-mx")
        self.assertEqual(preview["generation_context"]["document_language"], "en")
        first_pdf = self.client.get(preview["preview_pdf_url"])
        self.assertEqual(first_pdf.status_code, 200, first_pdf.text)
        self.assertEqual(first_pdf.headers.get("content-language"), "en")
        self.assertEqual(
            str(PdfReader(BytesIO(first_pdf.content)).trailer["/Root"]["/Lang"]),
            "en",
        )

        profile_locale = self.prepare_request(
            "page-fit-locale-changed", source_language="de",
            document_language="de",
        )
        self.assertEqual(profile_locale.status_code, 202, profile_locale.text)
        self.assertEqual(
            execute_operation(profile_locale.json()["operation_id"])["status"],
            "COMPLETED",
        )
        reopened_pdf = self.client.get(preview["preview_pdf_url"])
        self.assertEqual(reopened_pdf.status_code, 200, reopened_pdf.text)
        self.assertEqual(reopened_pdf.headers.get("content-language"), "en")
        self.assertEqual(reopened_pdf.content, first_pdf.content)

        generated = self.client.post(
            f"{url}/{preview['preview_id']}/generate",
            json={"reviewed": True},
        )
        self.assertEqual(generated.status_code, 200, generated.text)
        generated_payload = generated.json()
        self.assertEqual(generated_payload["source_language"], "de")
        self.assertEqual(generated_payload["document_language"], "en")
        rows = self.documents()
        by_version = {}
        for row in rows:
            by_version.setdefault(row["version"], {})[row["kind"]] = row
        self.assertEqual(set(by_version), {1, 2, 3})
        current = by_version[3]
        self.assertEqual(set(current), {"resume", "cover-letter"})
        for row in current.values():
            with self.subTest(kind=row["kind"]):
                context = row["generation_context"]
                self.assertEqual(context["source_language"], "de")
                self.assertEqual(context["document_language"], "en")
                for file_format in ("txt", "docx", "pdf"):
                    download = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assertEqual(download.status_code, 200, download.text)
                    self.assertEqual(download.headers.get("content-language"), "en")
                text = self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/txt",
                ).text
                self.assertIn(mixed_fact, text)
                document = Document(BytesIO(self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/docx",
                ).content))
                self.assertIn(
                    mixed_fact, "\n".join(p.text for p in document.paragraphs),
                )
                self.assertEqual({
                    run._element.rPr.find(qn("w:lang")).get(qn("w:val"))
                    for paragraph in document.paragraphs
                    for run in paragraph.runs
                    if run._element.rPr is not None
                    and run._element.rPr.find(qn("w:lang")) is not None
                }, {"en"})
                pdf = PdfReader(BytesIO(self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/pdf",
                ).content))
                self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), "en")
        for version, expected_source, expected_output in (
            (1, "es-mx", "es"), (2, "de", "de"), (3, "de", "en"),
        ):
            for row in by_version[version].values():
                context = row["generation_context"]
                self.assertEqual(context["source_language"], expected_source)
                self.assertEqual(context["document_language"], expected_output)
                download = self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/txt",
                )
                self.assertEqual(download.headers.get("content-language"), expected_output)

        explicit_preview = self.client.post(url, json={
            "target_pdf_pages": 1,
            "source_language": "ES-MX",
            "document_language": "FR",
        })
        self.assertEqual(explicit_preview.status_code, 200, explicit_preview.text)
        explicit = explicit_preview.json()
        self.assertEqual(explicit["generation_context"]["source_language"], "es-mx")
        self.assertEqual(explicit["generation_context"]["document_language"], "fr")
        changed_again = self.prepare_request(
            "page-fit-locale-changed-again", source_language="it",
            document_language="it",
        )
        self.assertEqual(changed_again.status_code, 202, changed_again.text)
        self.assertEqual(
            execute_operation(changed_again.json()["operation_id"])["status"],
            "COMPLETED",
        )
        explicit_generate = self.client.post(
            f"{url}/{explicit['preview_id']}/generate",
            json={"reviewed": True},
        )
        self.assertEqual(
            explicit_generate.status_code, 200, explicit_generate.text,
        )
        self.assertEqual(
            explicit_generate.json()["source_language"], "es-mx",
        )
        self.assertEqual(
            explicit_generate.json()["document_language"], "fr",
        )
        latest_version = max(row["version"] for row in self.documents())
        for row in self.documents():
            if row["version"] != latest_version:
                continue
            context = row["generation_context"]
            self.assertEqual(context["source_language"], "es-mx")
            self.assertEqual(context["document_language"], "fr")
            for file_format in ("txt", "docx", "pdf"):
                download = self.client.get(
                    f"/profiles/fixture/documents/{row['id']}/{file_format}",
                )
                self.assertEqual(download.status_code, 200, download.text)
                self.assertEqual(download.headers.get("content-language"), "fr")

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_client = TestClient(create_app(
            reopened_store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(reopened_client.close)
        reopened_rows = reopened_client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        ).json()["documents"]
        current_reopened = [
            row for row in reopened_rows if row["version"] == latest_version
        ]
        for row in current_reopened:
            txt = reopened_client.get(
                f"/profiles/fixture/documents/{row['id']}/txt",
            )
            self.assertEqual(txt.status_code, 200, txt.text)
            self.assertEqual(txt.headers.get("content-language"), "fr")
            self.assertIn(mixed_fact, txt.text)


if __name__ == "__main__":
    unittest.main()
