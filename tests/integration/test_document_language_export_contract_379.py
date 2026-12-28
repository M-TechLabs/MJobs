"""Persisted source/generated language metadata on document export and re-export (Refs #379)."""
from copy import deepcopy
import hashlib
import io
import json
import os
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from docx.oxml.ns import qn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import update

from apps.api.main import create_app
from apps.api.resume_workspace_editor import create_resume_workspace_editor_router
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.resume_workspace import resume_workspace_revisions
from packages.persistence.store import Store, identity
from services.discovery.pipeline import discover
from services.documents.resume_templates import list_resume_templates
from services.documents.tailor import target_fingerprint
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


MIXED_FACT = (
    "Python; Administraci" + unicodedata.normalize("NFD", "ón")
    + " de sistemas Linux; " + unicodedata.normalize("NFD", "Ñandú")
    + " y " + unicodedata.normalize("NFC", "Compañía")
)
MIXED_NAME = "Ana " + unicodedata.normalize("NFD", "Íñiguez")


class DocumentLanguageExportContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="mjobs-document-language-export-379-",
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'language.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile = deepcopy(PROFILE)
        profile["name"] = MIXED_NAME
        profile["facts"][0] = {**profile["facts"][0], "text": MIXED_FACT}
        self.store.save_profile(profile)
        self.fixture_context = fixture_server()
        self.origin = self.fixture_context.__enter__()
        self.addCleanup(self.fixture_context.__exit__, None, None, None)
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        self.job = next(
            row for row in self.store.jobs("fixture")
            if row.get("requisition") == "B"
        )
        self.application_id = identity(self.job["id"], "fixture")
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.store.url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(self.client.close)

    def prepare_documents(self, request_id, source_language, document_language):
        response = self.client.post("/applications", json={
            "profile_id": "fixture",
            "job_id": self.job["id"],
            "request_id": request_id,
            "source_language": source_language,
            "document_language": document_language,
        })
        self.assertEqual(response.status_code, 202, response.text)
        result = execute_operation(response.json()["operation_id"])
        self.assertEqual(result["status"], "COMPLETED", result)
        documents = self.client.get(
            f"/profiles/fixture/applications/{self.application_id}/documents",
        )
        self.assertEqual(documents.status_code, 200, documents.text)
        return documents.json()["documents"]

    def assert_export_language(self, response, language):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers.get("content-language"), language)

    def test_generated_re_export_keeps_persisted_language_after_another_locale_saved(self):
        rows = self.prepare_documents("export-language-es", "es-MX", "es")
        old_rows = {row["kind"]: row for row in rows if row["version"] == 1}
        self.assertEqual(set(old_rows), {"resume", "cover-letter"})
        old_outputs = {}
        for kind, row in old_rows.items():
            with self.subTest(kind=kind):
                context = row["generation_context"]
                self.assertEqual(context["source_language"], "es-mx")
                self.assertEqual(context["document_language"], "es")
                for file_format in ("txt", "docx", "pdf"):
                    download = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assert_export_language(download, "es")
                    self.assertEqual(
                        hashlib.sha256(download.content).hexdigest(),
                        row["sha256"][file_format],
                    )
                    old_outputs[(kind, file_format)] = download.content
                text = old_outputs[(kind, "txt")].decode("utf-8")
                self.assertIn(MIXED_FACT, text)
                self.assertIn(MIXED_NAME, text)
                document = Document(io.BytesIO(old_outputs[(kind, "docx")]))
                self.assertIn(
                    MIXED_FACT,
                    "\n".join(paragraph.text for paragraph in document.paragraphs),
                )
                tags = {
                    run._element.rPr.find(qn("w:lang")).get(qn("w:val"))
                    for paragraph in document.paragraphs
                    for run in paragraph.runs
                    if run._element.rPr is not None
                    and run._element.rPr.find(qn("w:lang")) is not None
                }
                self.assertEqual(tags, {"es"})
                pdf = PdfReader(io.BytesIO(old_outputs[(kind, "pdf")]))
                self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), "es")
                pdf_text = " ".join(
                    page.extract_text() or "" for page in pdf.pages
                )
                self.assertEqual(pdf_text.split(), text.split())

        newer = self.prepare_documents("export-language-fr", "fr", "fr")
        new_rows = [row for row in newer if row["version"] == 2]
        self.assertEqual({row["kind"] for row in new_rows}, {"resume", "cover-letter"})
        for row in new_rows:
            with self.subTest(new_kind=row["kind"]):
                self.assertEqual(row["generation_context"]["source_language"], "fr")
                self.assertEqual(row["generation_context"]["document_language"], "fr")
                for file_format in ("txt", "docx", "pdf"):
                    download = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assert_export_language(download, "fr")
                    self.assertEqual(
                        hashlib.sha256(download.content).hexdigest(),
                        row["sha256"][file_format],
                    )

        for kind, row in old_rows.items():
            with self.subTest(reexport_kind=kind):
                for file_format in ("txt", "docx", "pdf"):
                    download = self.client.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assert_export_language(download, "es")
                    self.assertEqual(
                        download.content, old_outputs[(kind, file_format)],
                    )
                text = old_outputs[(kind, "txt")].decode("utf-8")
                self.assertIn(MIXED_FACT, text)
                self.assertIn(MIXED_NAME, text)

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened = TestClient(create_app(
            reopened_store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(reopened.close)
        for kind, row in old_rows.items():
            with self.subTest(reopened_kind=kind):
                for file_format in ("txt", "docx", "pdf"):
                    download = reopened.get(
                        f"/profiles/fixture/documents/{row['id']}/{file_format}",
                    )
                    self.assert_export_language(download, "es")
                    self.assertEqual(
                        download.content, old_outputs[(kind, file_format)],
                    )

        resume = next(row for row in new_rows if row["kind"] == "resume")
        base_context = dict(resume["generation_context"])
        for overrides in (
            {"source_language": "fr", "document_language": None},
            {"source_language": "fr", "document_language": "fr_FR"},
            {"source_language": "fr", "document_language": "a" * 65},
            {"source_language": "fr", "document_language": 7},
        ):
            context = {**base_context, **overrides}
            if context["document_language"] is None:
                context.pop("document_language")
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == resume["id"],
                ).values(generation_context=context))
            with self.subTest(malformed=overrides["document_language"]):
                download = self.client.get(
                    f"/profiles/fixture/documents/{resume['id']}/txt",
                )
                self.assertEqual(download.status_code, 200, download.text)
                self.assertIsNone(download.headers.get("content-language"))
                self.assertEqual(
                    hashlib.sha256(download.content).hexdigest(),
                    resume["sha256"]["txt"],
                )

    def _workspace_client(self):
        app = FastAPI()
        app.include_router(create_resume_workspace_editor_router(self.store))
        return TestClient(app)

    def test_workspace_re_export_keeps_per_revision_language_after_another_locale_saved(self):
        profile = self.store.profile("fixture")
        template = next(
            row for row in list_resume_templates()
            if row["template_id"] == "verified-headings-v1"
        )
        sections = [
            {"section_id": "experience", "visible": True, "position": 0,
             "fact_ids": ["python"]},
            {"section_id": "skill", "visible": True, "position": 1,
             "fact_ids": ["sql"]},
        ]
        job_fingerprint = target_fingerprint(
            self.store.job(self.job["id"], "fixture"),
        )
        base_path = f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace"

        def preview_body(**overrides):
            body = {
                "template_id": template["template_id"],
                "sections": sections,
                "expected_profile_version": profile["version"],
                "expected_job_fingerprint": job_fingerprint,
                "expected_template_version": template["version"],
            }
            body.update(overrides)
            return body

        def save_body(preview, request_id, **overrides):
            body = {
                "expected_version": None,
                "profile_version": profile["version"],
                "job_fingerprint": job_fingerprint,
                "template_id": template["template_id"],
                "sections": sections,
                "preview_fingerprint": preview["preview_fingerprint"],
                "reviewed": True,
                "request_id": request_id,
            }
            body.update(overrides)
            return body

        with self._workspace_client() as client:
            tagged_preview = client.post(
                base_path + "/preview",
                json=preview_body(
                    source_language="ES-mx", document_language="ES",
                ),
            )
            self.assertEqual(tagged_preview.status_code, 200, tagged_preview.text)
            tagged_save = client.put(
                base_path,
                json=save_body(
                    tagged_preview.json(), "export-language-1",
                    source_language="ES-mx", document_language="ES",
                ),
            )
            self.assertEqual(tagged_save.status_code, 200, tagged_save.text)
            for suffix in ("docx", "pdf", "txt", "text"):
                download = client.get(f"{base_path}/versions/1/{suffix}")
                self.assert_export_language(download, "es")
                if suffix in {"txt", "text"}:
                    self.assertIn(MIXED_FACT, download.text)
                    self.assertIn(MIXED_NAME, download.text)
                if suffix == "pdf":
                    pdf = PdfReader(io.BytesIO(download.content))
                    self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), "es")
                if suffix == "docx":
                    document = Document(io.BytesIO(download.content))
                    self.assertIn(
                        MIXED_FACT,
                        "\n".join(p.text for p in document.paragraphs),
                    )
                    tags = {
                        run._element.rPr.find(qn("w:lang")).get(qn("w:val"))
                        for paragraph in document.paragraphs
                        for run in paragraph.runs
                        if run._element.rPr is not None
                        and run._element.rPr.find(qn("w:lang")) is not None
                    }
                    self.assertEqual(tags, {"es"})

            untagged_preview = client.post(
                base_path + "/preview",
                json=preview_body(expected_workspace_version=1),
            )
            self.assertEqual(untagged_preview.status_code, 200, untagged_preview.text)
            untagged_save = client.put(
                base_path,
                json=save_body(
                    untagged_preview.json(), "export-language-2",
                    expected_version=1,
                ),
            )
            self.assertEqual(untagged_save.status_code, 200, untagged_save.text)
            for suffix in ("docx", "pdf", "txt", "text"):
                download = client.get(f"{base_path}/versions/2/{suffix}")
                self.assertEqual(download.status_code, 200, download.text)
                self.assertIsNone(download.headers.get("content-language"))
            still_tagged = client.get(f"{base_path}/versions/1/txt")
            self.assert_export_language(still_tagged, "es")

            other_locale_preview = client.post(
                base_path + "/preview",
                json=preview_body(
                    expected_workspace_version=2, document_language="fr",
                ),
            )
            self.assertEqual(
                other_locale_preview.status_code, 200, other_locale_preview.text,
            )
            other_locale_save = client.put(
                base_path,
                json=save_body(
                    other_locale_preview.json(), "export-language-3",
                    expected_version=2, document_language="fr",
                ),
            )
            self.assertEqual(
                other_locale_save.status_code, 200, other_locale_save.text,
            )
            other_locale = client.get(f"{base_path}/versions/3/text")
            self.assert_export_language(other_locale, "fr")
            old_again = client.get(f"{base_path}/versions/1/docx")
            self.assert_export_language(old_again, "es")
            untagged_again = client.get(f"{base_path}/versions/2/pdf")
            self.assertEqual(untagged_again.status_code, 200, untagged_again.text)
            self.assertIsNone(untagged_again.headers.get("content-language"))

            with self.store.engine.begin() as connection:
                connection.execute(update(resume_workspace_revisions).where(
                    resume_workspace_revisions.c.profile_id == "fixture",
                    resume_workspace_revisions.c.job_id == self.job["id"],
                    resume_workspace_revisions.c.version == 3,
                ).values(source_refs=json.dumps({
                    "facts": [],
                    "language": {
                        "source_language": "fr",
                        "document_language": "es_ES",
                    },
                })))
            malformed = client.get(f"{base_path}/versions/3/docx")
            self.assertEqual(malformed.status_code, 200, malformed.text)
            self.assertIsNone(malformed.headers.get("content-language"))
            document = Document(io.BytesIO(malformed.content))
            for paragraph in document.paragraphs:
                for run in paragraph.runs:
                    properties = run._element.rPr
                    marker = (
                        properties.find(qn("w:lang"))
                        if properties is not None else None
                    )
                    self.assertIsNone(marker)


if __name__ == "__main__":
    unittest.main()
