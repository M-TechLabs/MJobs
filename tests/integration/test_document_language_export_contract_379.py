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
from sqlalchemy import select, update

from apps.api.main import create_app
from apps.api.profile_restore import create_profile_restore_router
from apps.api.resume_page_fit import create_resume_page_fit_router
from apps.api.resume_workspace_editor import create_resume_workspace_editor_router
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.resume_workspace import resume_workspace_revisions
from packages.persistence.store import Store, identity
from services.data_export import export_profile_backup
from services.discovery.pipeline import discover
from services.documents.generate import prepare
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

    def test_restored_metadata_without_language_field_versus_current_generation(self):
        source_profile = self.store.profile("fixture")
        template = next(
            row for row in list_resume_templates()
            if row["template_id"] == "verified-headings-v1"
        )
        fact_ids = [row["fact_id"] for row in source_profile["facts"]]
        sections = [
            {"section_id": "experience", "visible": True, "position": 0,
             "fact_ids": [fact_ids[0]]},
            {"section_id": "skill", "visible": True, "position": 1,
             "fact_ids": [fact_ids[1]]},
        ]
        source_workspace_api = FastAPI()
        source_workspace_api.include_router(
            create_resume_workspace_editor_router(self.store),
        )
        with TestClient(source_workspace_api) as client:
            source_path = (
                f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace"
            )
            preview = client.post(source_path + "/preview", json={
                "template_id": template["template_id"],
                "sections": sections,
                "expected_profile_version": source_profile["version"],
                "expected_job_fingerprint": target_fingerprint(
                    self.store.job(self.job["id"], "fixture"),
                ),
                "expected_template_version": template["version"],
            })
            self.assertEqual(preview.status_code, 200, preview.text)
            saved = client.put(source_path, json={
                "expected_version": None,
                "profile_version": source_profile["version"],
                "job_fingerprint": target_fingerprint(
                    self.store.job(self.job["id"], "fixture"),
                ),
                "template_id": template["template_id"],
                "sections": sections,
                "preview_fingerprint": preview.json()["preview_fingerprint"],
                "reviewed": True,
                "request_id": "restored-source-workspace",
            })
            self.assertEqual(saved.status_code, 200, saved.text)
        source_documents = self.prepare_documents(
            "restored-source-documents", "es-MX", "es",
        )
        self.assertEqual(
            {row["kind"] for row in source_documents}, {"resume", "cover-letter"},
        )
        self.assertTrue(all(
            row["generation_context"]["document_language"] == "es"
            for row in source_documents
        ))
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root,
        )

        target_root = self.root / "restored-target"
        target_root.mkdir()
        target = Store(
            f"sqlite:///{(self.root / 'restored-target.db').as_posix()}",
        )
        self.addCleanup(target.engine.dispose)
        target.migrate()
        target.bind_workspace_mode("FIXTURE")
        restore_api = FastAPI()
        restore_api.include_router(
            create_profile_restore_router(target, target_root),
        )
        with TestClient(restore_api) as restore_client:
            preview = restore_client.post(
                "/profile-restores/preview", json={"backup": backup},
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            restored = restore_client.post("/profile-restores", json={
                "backup": backup,
                "request_id": "restored-language-readback",
                "expected_fingerprint": preview.json()["fingerprint"],
                "confirmed": True,
            })
            self.assertEqual(restored.status_code, 201, restored.text)
            restored_profile_id = restored.json()["profile_id"]

        with target.engine.connect() as connection:
            restored_docs = connection.execute(
                select(m.documents).join(
                    m.applications,
                    m.documents.c.application_id == m.applications.c.id,
                ).where(m.applications.c.profile_id == restored_profile_id)
            ).mappings().all()
            restored_app = connection.execute(select(m.applications).where(
                m.applications.c.profile_id == restored_profile_id,
            )).mappings().one()
            from packages.persistence import resume_workspace as workspace
            restored_workspaces = connection.execute(
                select(workspace.resume_workspace_revisions).where(
                    workspace.resume_workspace_revisions.c.profile_id
                    == restored_profile_id,
                )
            ).mappings().all()
        self.assertEqual({row["kind"] for row in restored_docs}, {
            "resume", "cover-letter",
        })
        self.assertTrue(all(
            row["generation_context"] is None for row in restored_docs
        ))
        self.assertEqual(len(restored_workspaces), 1)
        self.assertNotIn(
            "language", restored_workspaces[0]["source_refs"],
        )
        restored_job = next(
            row for row in target.jobs(restored_profile_id)
            if row["requisition"] == "B"
        )
        target_environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": target.url,
            "MJOBS_OUTPUT_DIR": str(target_root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        target_environment.start()
        self.addCleanup(target_environment.stop)
        with target.engine.begin() as connection:
            connection.execute(update(m.facts).where(
                m.facts.c.profile_id == restored_profile_id,
            ).values(verified=True, user_approved=True, confidence=100))
        prepare(
            target, restored_job["id"], restored_profile_id, target_root,
            route_mode="THIS_ROUTE", route_id=restored_app["route_id"],
            source_language="es-MX", document_language="es",
        )
        restored_profile = target.profile(restored_profile_id)
        restored_fact_ids = [
            row["fact_id"] for row in restored_profile["facts"]
        ]
        restored_sections = [
            {"section_id": "experience", "visible": True, "position": 0,
             "fact_ids": [restored_fact_ids[0]]},
            {"section_id": "skill", "visible": True, "position": 1,
             "fact_ids": [restored_fact_ids[1]]},
        ]
        restored_fingerprint = target_fingerprint(
            target.job(restored_job["id"], restored_profile_id),
        )
        workspace_path = (
            f"/profiles/{restored_profile_id}/jobs/{restored_job['id']}"
            "/resume-workspace"
        )
        workspace_api = FastAPI()
        workspace_api.include_router(
            create_resume_workspace_editor_router(target),
        )
        with TestClient(workspace_api) as workspace_client:
            tagged_preview = workspace_client.post(
                workspace_path + "/preview", json={
                    "template_id": template["template_id"],
                    "sections": restored_sections,
                    "expected_profile_version": restored_profile["version"],
                    "expected_job_fingerprint": restored_fingerprint,
                    "expected_template_version": template["version"],
                    "expected_workspace_version": 1,
                    "source_language": "es-MX",
                    "document_language": "es",
                },
            )
            self.assertEqual(tagged_preview.status_code, 200, tagged_preview.text)
            tagged_save = workspace_client.put(workspace_path, json={
                "expected_version": 1,
                "profile_version": restored_profile["version"],
                "job_fingerprint": restored_fingerprint,
                "template_id": template["template_id"],
                "sections": restored_sections,
                "preview_fingerprint": tagged_preview.json()["preview_fingerprint"],
                "reviewed": True,
                "request_id": "restored-current-workspace",
                "source_language": "es-MX",
                "document_language": "es",
            })
            self.assertEqual(tagged_save.status_code, 200, tagged_save.text)
            current_version = tagged_save.json()["workspace_revision"]["version"]
            self.assertEqual(current_version, 2)

        target_app = create_app(
            target, self.origin, target_root, operation_mode="FIXTURE",
        )
        with TestClient(target_app) as client:
            documents = client.get(
                f"/profiles/{restored_profile_id}/applications/"
                f"{restored_app['id']}/documents",
            )
            self.assertEqual(documents.status_code, 200, documents.text)
            rows = documents.json()["documents"]
            restored_rows = {
                row["kind"]: row for row in rows if row["version"] == 1
            }
            current_rows = {
                row["kind"]: row for row in rows if row["version"] == 2
            }
            self.assertEqual(set(restored_rows), {"resume", "cover-letter"})
            self.assertEqual(set(current_rows), {"resume", "cover-letter"})
            for row in restored_rows.values():
                self.assertIsNone(row["generation_context"])
            for row in current_rows.values():
                context = row["generation_context"]
                self.assertEqual(context["source_language"], "es-mx")
                self.assertEqual(context["document_language"], "es")

            restored_outputs = {}
            for file_format in ("txt", "docx", "pdf"):
                restored_download = client.get(
                    f"/profiles/{restored_profile_id}/documents/"
                    f"{restored_rows['resume']['id']}/{file_format}",
                )
                self.assertEqual(
                    restored_download.status_code, 200,
                    restored_download.text,
                )
                self.assertIsNone(
                    restored_download.headers.get("content-language"),
                )
                restored_outputs[file_format] = restored_download.content
            restored_text = restored_outputs["txt"].decode("utf-8")
            self.assertIn(MIXED_FACT, restored_text)
            restored_docx = Document(io.BytesIO(restored_outputs["docx"]))
            self.assertIn(
                MIXED_FACT,
                "\n".join(p.text for p in restored_docx.paragraphs),
            )
            restored_pdf = PdfReader(io.BytesIO(restored_outputs["pdf"]))
            restored_pdf_text = " ".join(
                page.extract_text() or "" for page in restored_pdf.pages
            )
            self.assertEqual(restored_pdf_text.split(), restored_text.split())
            for kind, row in current_rows.items():
                with self.subTest(current_kind=kind):
                    for file_format in ("txt", "docx", "pdf"):
                        download = client.get(
                            f"/profiles/{restored_profile_id}/documents/"
                            f"{row['id']}/{file_format}",
                        )
                        self.assert_export_language(download, "es")
                    text = client.get(
                        f"/profiles/{restored_profile_id}/documents/"
                        f"{row['id']}/txt",
                    ).text
                    self.assertIn(MIXED_FACT, text)
                    document = Document(io.BytesIO(client.get(
                        f"/profiles/{restored_profile_id}/documents/"
                        f"{row['id']}/docx",
                    ).content))
                    self.assertIn(
                        MIXED_FACT,
                        "\n".join(paragraph.text for paragraph in document.paragraphs),
                    )
                    pdf = PdfReader(io.BytesIO(client.get(
                        f"/profiles/{restored_profile_id}/documents/"
                        f"{row['id']}/pdf",
                    ).content))
                    self.assertEqual(str(pdf.trailer["/Root"]["/Lang"]), "es")

            for suffix in ("txt", "text", "docx", "pdf"):
                restored_export = client.get(
                    f"{workspace_path}/versions/1/{suffix}",
                )
                self.assertEqual(
                    restored_export.status_code, 200, restored_export.text,
                )
                self.assertIsNone(
                    restored_export.headers.get("content-language"),
                )
                current_export = client.get(
                    f"{workspace_path}/versions/2/{suffix}",
                )
                self.assert_export_language(current_export, "es")
                if suffix in {"txt", "text"}:
                    self.assertIn(MIXED_FACT, restored_export.text)
                    self.assertIn(MIXED_FACT, current_export.text)
                if suffix == "docx":
                    restored_docx = Document(io.BytesIO(restored_export.content))
                    for paragraph in restored_docx.paragraphs:
                        for run in paragraph.runs:
                            properties = run._element.rPr
                            marker = (
                                properties.find(qn("w:lang"))
                                if properties is not None else None
                            )
                            self.assertIsNone(marker)
                if suffix == "pdf":
                    restored_pdf = PdfReader(io.BytesIO(restored_export.content))
                    self.assertNotIn("/Lang", restored_pdf.trailer["/Root"])
                    current_pdf = PdfReader(io.BytesIO(current_export.content))
                    self.assertEqual(
                        str(current_pdf.trailer["/Root"]["/Lang"]), "es",
                    )
            old_again = client.get(f"{workspace_path}/versions/1/txt")
            self.assertEqual(old_again.status_code, 200, old_again.text)
            self.assertIsNone(old_again.headers.get("content-language"))

    def test_restore_and_regeneration_keep_per_revision_language_and_body(self):
        source_profile = self.store.profile("fixture")
        template = next(
            row for row in list_resume_templates()
            if row["template_id"] == "verified-headings-v1"
        )
        fact_ids = [row["fact_id"] for row in source_profile["facts"]]
        sections = [
            {"section_id": "experience", "visible": True, "position": 0,
             "fact_ids": [fact_ids[0]]},
            {"section_id": "skill", "visible": True, "position": 1,
             "fact_ids": [fact_ids[1]]},
        ]
        source_path = f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace"
        source_fingerprint = target_fingerprint(
            self.store.job(self.job["id"], "fixture"),
        )
        source_api = FastAPI()
        source_api.include_router(
            create_resume_workspace_editor_router(self.store),
        )
        with TestClient(source_api) as client:
            def preview_body(**overrides):
                body = {
                    "template_id": template["template_id"],
                    "sections": sections,
                    "expected_profile_version": source_profile["version"],
                    "expected_job_fingerprint": source_fingerprint,
                    "expected_template_version": template["version"],
                }
                body.update(overrides)
                return body

            def save_workspace(version_request, request_id, **overrides):
                preview = client.post(
                    source_path + "/preview",
                    json=preview_body(**overrides),
                )
                self.assertEqual(preview.status_code, 200, preview.text)
                body = {
                    "expected_version": version_request,
                    "profile_version": source_profile["version"],
                    "job_fingerprint": source_fingerprint,
                    "template_id": template["template_id"],
                    "sections": sections,
                    "preview_fingerprint": preview.json()["preview_fingerprint"],
                    "reviewed": True,
                    "request_id": request_id,
                }
                body.update({
                    key: value for key, value in overrides.items()
                    if key in {"source_language", "document_language"}
                })
                saved = client.put(source_path, json=body)
                self.assertEqual(saved.status_code, 200, saved.text)
                return saved.json()["workspace_revision"]

            valid_source = save_workspace(
                None, "legacy-valid", source_language="es-MX",
                document_language="es",
            )
            invalid_preview = preview_body(
                expected_workspace_version=1,
                source_language="fr", document_language="fr",
            )
            invalid_preview_response = client.post(
                source_path + "/preview", json=invalid_preview,
            )
            self.assertEqual(
                invalid_preview_response.status_code, 200,
                invalid_preview_response.text,
            )
            invalid_save = client.put(source_path, json={
                "expected_version": 1,
                "profile_version": source_profile["version"],
                "job_fingerprint": source_fingerprint,
                "template_id": template["template_id"],
                "sections": sections,
                "preview_fingerprint": invalid_preview_response.json()[
                    "preview_fingerprint"
                ],
                "reviewed": True,
                "request_id": "legacy-invalid",
                "source_language": "fr",
                "document_language": "fr",
            })
            self.assertEqual(invalid_save.status_code, 200, invalid_save.text)
            invalid_source = invalid_save.json()["workspace_revision"]
        valid_text = "Revisión restaurada válida\n" + MIXED_FACT
        invalid_text = "Revisión restaurada heredada inválida\n" + MIXED_FACT
        with self.store.engine.begin() as connection:
            connection.execute(update(resume_workspace_revisions).where(
                resume_workspace_revisions.c.id == valid_source["id"],
            ).values(rendered_text=valid_text))
            connection.execute(update(resume_workspace_revisions).where(
                resume_workspace_revisions.c.id == invalid_source["id"],
            ).values(
                rendered_text=invalid_text,
                source_refs={
                    "facts": [],
                    "language": {
                        "source_language": "fr",
                        "document_language": "es_ES",
                    },
                },
            ))
        self.prepare_documents(
            "restored-history-source", "es-MX", "es",
        )
        backup = export_profile_backup(
            self.store, "fixture", output_dir=self.root,
        )

        target_root = self.root / "restored-history-target"
        target_root.mkdir()
        target = Store(
            f"sqlite:///{(self.root / 'restored-history.db').as_posix()}",
        )
        self.addCleanup(target.engine.dispose)
        target.migrate()
        target.bind_workspace_mode("FIXTURE")
        restore_api = FastAPI()
        restore_api.include_router(
            create_profile_restore_router(target, target_root),
        )
        with TestClient(restore_api) as restore_client:
            preview = restore_client.post(
                "/profile-restores/preview", json={"backup": backup},
            )
            self.assertEqual(preview.status_code, 200, preview.text)
            restored = restore_client.post("/profile-restores", json={
                "backup": backup,
                "request_id": "restored-history-readback",
                "expected_fingerprint": preview.json()["fingerprint"],
                "confirmed": True,
            })
            self.assertEqual(restored.status_code, 201, restored.text)
            restored_profile_id = restored.json()["profile_id"]

        with target.engine.connect() as connection:
            restored_app = connection.execute(select(m.applications).where(
                m.applications.c.profile_id == restored_profile_id,
            )).mappings().one()
            from packages.persistence import resume_workspace as workspace
            restored_workspaces = connection.execute(
                select(workspace.resume_workspace_revisions).where(
                    workspace.resume_workspace_revisions.c.profile_id
                    == restored_profile_id,
                ).order_by(workspace.resume_workspace_revisions.c.version)
            ).mappings().all()
        self.assertEqual(
            [row["version"] for row in restored_workspaces], [1, 2],
        )
        self.assertEqual(
            restored_workspaces[0]["source_refs"]["language"],
            {"source_language": "es-mx", "document_language": "es"},
        )
        self.assertEqual(
            restored_workspaces[1]["source_refs"]["language"],
            {"source_language": "fr", "document_language": "es_ES"},
        )
        restored_job = next(
            row for row in target.jobs(restored_profile_id)
            if row["requisition"] == "B"
        )
        target_environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": target.url,
            "MJOBS_OUTPUT_DIR": str(target_root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        target_environment.start()
        self.addCleanup(target_environment.stop)
        with target.engine.begin() as connection:
            connection.execute(update(m.facts).where(
                m.facts.c.profile_id == restored_profile_id,
            ).values(verified=True, user_approved=True, confidence=100))
        prepare(
            target, restored_job["id"], restored_profile_id, target_root,
            route_mode="THIS_ROUTE", route_id=restored_app["route_id"],
            source_language="fr", document_language="fr",
        )
        prepare(
            target, restored_job["id"], restored_profile_id, target_root,
            route_mode="THIS_ROUTE", route_id=restored_app["route_id"],
            source_language="es-MX", document_language="es",
        )

        restored_profile = target.profile(restored_profile_id)
        restored_fact_ids = [
            row["fact_id"] for row in restored_profile["facts"]
        ]
        restored_sections = [
            {"section_id": "experience", "visible": True, "position": 0,
             "fact_ids": [restored_fact_ids[0]]},
            {"section_id": "skill", "visible": True, "position": 1,
             "fact_ids": [restored_fact_ids[1]]},
        ]
        restored_fingerprint = target_fingerprint(
            target.job(restored_job["id"], restored_profile_id),
        )
        workspace_path = (
            f"/profiles/{restored_profile_id}/jobs/{restored_job['id']}"
            "/resume-workspace"
        )
        workspace_api = FastAPI()
        workspace_api.include_router(
            create_resume_workspace_editor_router(target),
        )
        with TestClient(workspace_api) as workspace_client:
            current_preview = workspace_client.post(
                workspace_path + "/preview", json={
                    "template_id": template["template_id"],
                    "sections": restored_sections,
                    "expected_profile_version": restored_profile["version"],
                    "expected_job_fingerprint": restored_fingerprint,
                    "expected_template_version": template["version"],
                    "expected_workspace_version": 2,
                    "source_language": "es-MX",
                    "document_language": "es",
                },
            )
            self.assertEqual(
                current_preview.status_code, 200, current_preview.text,
            )
            current_save = workspace_client.put(workspace_path, json={
                "expected_version": 2,
                "profile_version": restored_profile["version"],
                "job_fingerprint": restored_fingerprint,
                "template_id": template["template_id"],
                "sections": restored_sections,
                "preview_fingerprint": current_preview.json()[
                    "preview_fingerprint"
                ],
                "reviewed": True,
                "request_id": "restored-current-history",
                "source_language": "es-MX",
                "document_language": "es",
            })
            self.assertEqual(current_save.status_code, 200, current_save.text)
            self.assertEqual(
                current_save.json()["workspace_revision"]["version"], 3,
            )

        target_app = create_app(
            target, self.origin, target_root, operation_mode="FIXTURE",
        )
        with TestClient(target_app) as client:
            rows = client.get(
                f"/profiles/{restored_profile_id}/applications/"
                f"{restored_app['id']}/documents",
            ).json()["documents"]
            by_version = {}
            for row in rows:
                by_version.setdefault(row["version"], {})[row["kind"]] = row
            self.assertEqual(set(by_version), {1, 2, 3})
            self.assertTrue(all(
                row["generation_context"] is None
                for row in by_version[1].values()
            ))
            for version, language in ((2, "fr"), (3, "es")):
                for row in by_version[version].values():
                    for file_format in ("txt", "docx", "pdf"):
                        download = client.get(
                            f"/profiles/{restored_profile_id}/documents/"
                            f"{row['id']}/{file_format}",
                        )
                        self.assert_export_language(download, language)
                    text = client.get(
                        f"/profiles/{restored_profile_id}/documents/"
                        f"{row['id']}/txt",
                    ).text
                    self.assertIn(MIXED_FACT, text)
            restored_resume = by_version[1]["resume"]
            for file_format in ("txt", "docx", "pdf"):
                download = client.get(
                    f"/profiles/{restored_profile_id}/documents/"
                    f"{restored_resume['id']}/{file_format}",
                )
                self.assertEqual(download.status_code, 200, download.text)
                self.assertIsNone(download.headers.get("content-language"))
            self.assertIn(
                MIXED_FACT,
                client.get(
                    f"/profiles/{restored_profile_id}/documents/"
                    f"{restored_resume['id']}/txt",
                ).text,
            )
            expected_workspace = {
                1: ("es", valid_text),
                2: (None, invalid_text),
                3: ("es", None),
            }
            for version, (language, expected_text) in expected_workspace.items():
                for suffix in ("txt", "text", "docx", "pdf"):
                    export = client.get(
                        f"{workspace_path}/versions/{version}/{suffix}",
                    )
                    self.assertEqual(export.status_code, 200, export.text)
                    if language is None:
                        self.assertIsNone(
                            export.headers.get("content-language"),
                        )
                    else:
                        self.assert_export_language(export, language)
                    if expected_text is not None and suffix in {"txt", "text"}:
                        self.assertEqual(export.text, expected_text)
                    if suffix == "docx":
                        document = Document(io.BytesIO(export.content))
                        tags = {
                            run._element.rPr.find(qn("w:lang")).get(qn("w:val"))
                            for paragraph in document.paragraphs
                            for run in paragraph.runs
                            if run._element.rPr is not None
                            and run._element.rPr.find(qn("w:lang")) is not None
                        }
                        if language is None:
                            self.assertEqual(tags, set())
                        else:
                            self.assertEqual(tags, {language})
                        if expected_text is not None:
                            self.assertEqual(
                                [p.text for p in document.paragraphs],
                                expected_text.splitlines(),
                            )
                    if suffix == "pdf":
                        pdf = PdfReader(io.BytesIO(export.content))
                        if language is None:
                            self.assertNotIn("/Lang", pdf.trailer["/Root"])
                        else:
                            self.assertEqual(
                                str(pdf.trailer["/Root"]["/Lang"]), language,
                            )
            self.assert_export_language(
                client.get(f"{workspace_path}/versions/1/txt"), "es",
            )
            self.assertIsNone(
                client.get(
                    f"{workspace_path}/versions/2/txt",
                ).headers.get("content-language"),
            )
            for context, language in (
                ({"source_language": "es-mx", "document_language": "es_ES"}, None),
                ({"source_language": "es-mx", "document_language": "ES"}, "es"),
            ):
                with target.engine.begin() as connection:
                    connection.execute(update(m.documents).where(
                        m.documents.c.id == restored_resume["id"],
                    ).values(generation_context=context))
                for file_format in ("txt", "docx", "pdf"):
                    download = client.get(
                        f"/profiles/{restored_profile_id}/documents/"
                        f"{restored_resume['id']}/{file_format}",
                    )
                    self.assertEqual(download.status_code, 200, download.text)
                    if language is None:
                        self.assertIsNone(
                            download.headers.get("content-language"),
                        )
                    else:
                        self.assert_export_language(download, language)
            self.assertIn(
                MIXED_FACT,
                client.get(
                    f"/profiles/{restored_profile_id}/documents/"
                    f"{restored_resume['id']}/txt",
                ).text,
            )

    def test_page_fit_preview_pdf_declares_only_valid_stored_preview_language(self):
        preview_root = self.root / ".page-fit-previews"
        preview_root.mkdir()
        preview_language = {
            "source_language": "es-mx",
            "document_language": "ES",
        }
        calls = []

        def preview_runner(store, profile_id, job_id, output_dir, target_pdf_pages):
            calls.append((profile_id, job_id, target_pdf_pages))
            path = preview_root / f"preview-{len(calls)}.pdf"
            path.write_bytes(b"%PDF-1.7\nsynthetic preview")
            return {
                "profile_version": store.profile(profile_id)["version"],
                "job_fingerprint": "f" * 64,
                "preview_pdf_path": str(path),
                "page_fit": {
                    "page_target": target_pdf_pages,
                    "page_count": target_pdf_pages,
                    "attempts": 1,
                    "measurement_available": True,
                    "target_met": True,
                    "reason": None,
                    "omitted_facts": [],
                },
                **preview_language,
            }

        def generate_runner(store, profile_id, job_id, output_dir, preview):
            return {"application_id": "prepared-app", "submit": False}

        app = FastAPI()
        app.include_router(create_resume_page_fit_router(
            self.store, self.root,
            preview_runner=preview_runner,
            generate_runner=generate_runner,
        ))
        url = (
            f"/profiles/fixture/jobs/{self.job['id']}/resume-page-fit-previews"
        )
        with TestClient(app) as client:
            for language, expected_header in (
                ({"source_language": "es-mx", "document_language": "ES"}, "es"),
                ({"source_language": "es-mx", "document_language": "es_ES"}, None),
                ({"source_language": "es-mx"}, None),
                ({"source_language": "es-mx", "document_language": "a" * 65}, None),
            ):
                preview_language.clear()
                preview_language.update(language)
                preview = client.post(url, json={"target_pdf_pages": 1})
                self.assertEqual(preview.status_code, 200, preview.text)
                payload = preview.json()
                download = client.get(payload["preview_pdf_url"])
                self.assertEqual(download.status_code, 200, download.text)
                self.assertEqual(
                    download.headers.get("content-language"), expected_header,
                )
                self.assertEqual(
                    payload["generation_context"].get("document_language"),
                    None if expected_header is None else expected_header,
                )

    def test_page_fit_legacy_nested_preview_language_survives_regeneration(self):
        preview_root = self.root / ".page-fit-previews"
        preview_root.mkdir()
        preview_context = {
            "source_language": "ES-mx",
            "document_language": "ES",
        }
        calls = []
        generated_payloads = []

        def preview_runner(store, profile_id, job_id, output_dir, target_pdf_pages):
            calls.append((profile_id, job_id, target_pdf_pages))
            preview_root.mkdir(parents=True, exist_ok=True)
            path = preview_root / f"legacy-preview-{len(calls)}.pdf"
            path.write_bytes(b"%PDF-1.7\nlegacy nested preview")
            return {
                "profile_version": store.profile(profile_id)["version"],
                "job_fingerprint": "f" * 64,
                "preview_pdf_path": str(path),
                "generation_context": {
                    "page_fit": {
                        "page_target": target_pdf_pages,
                        "page_count": target_pdf_pages,
                        "attempts": 1,
                        "measurement_available": True,
                        "target_met": True,
                        "reason": None,
                        "omitted_facts": [],
                    },
                    **preview_context,
                },
            }

        def generate_runner(store, profile_id, job_id, output_dir, preview):
            generated_payloads.append(preview)
            return {"application_id": "prepared-app", "submit": False}

        app = FastAPI()
        app.include_router(create_resume_page_fit_router(
            self.store, self.root,
            preview_runner=preview_runner,
            generate_runner=generate_runner,
        ))
        url = (
            f"/profiles/fixture/jobs/{self.job['id']}/resume-page-fit-previews"
        )
        with TestClient(app) as client:
            valid = client.post(url, json={"target_pdf_pages": 1})
            self.assertEqual(valid.status_code, 200, valid.text)
            valid_payload = valid.json()
            self.assertEqual(
                valid_payload["generation_context"]["source_language"], "es-mx",
            )
            self.assertEqual(
                valid_payload["generation_context"]["document_language"], "es",
            )
            first = client.get(valid_payload["preview_pdf_url"])
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.headers.get("content-language"), "es")
            second = client.get(valid_payload["preview_pdf_url"])
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second.headers.get("content-language"), "es")
            self.assertEqual(second.content, first.content)
            generated = client.post(
                f"{url}/{valid_payload['preview_id']}/generate",
                json={"reviewed": True},
            )
            self.assertEqual(generated.status_code, 200, generated.text)
            self.assertEqual(
                generated_payloads[-1].get("source_language"), "es-mx",
            )
            self.assertEqual(
                generated_payloads[-1].get("document_language"), "es",
            )

            for malformed, expected_source, expected_document, expected_header in (
                ({"source_language": "es-mx", "document_language": "es_ES"},
                 "es-mx", None, None),
                ({"source_language": "es-mx"}, "es-mx", None, None),
                ({"source_language": "es-mx", "document_language": "a" * 65},
                 "es-mx", None, None),
                ({"document_language": "ES"}, None, "es", "es"),
                ({"source_language": "English", "document_language": "ES"},
                 None, "es", "es"),
                ({"source_language": "English", "document_language": 7},
                 None, None, None),
            ):
                preview_context.clear()
                preview_context.update(malformed)
                response = client.post(url, json={"target_pdf_pages": 1})
                self.assertEqual(response.status_code, 200, response.text)
                payload = response.json()
                self.assertEqual(
                    payload["generation_context"].get("source_language"),
                    expected_source,
                )
                self.assertEqual(
                    payload["generation_context"].get("document_language"),
                    expected_document,
                )
                download = client.get(payload["preview_pdf_url"])
                self.assertEqual(download.status_code, 200, download.text)
                self.assertEqual(
                    download.headers.get("content-language"),
                    expected_header,
                )
                generated = client.post(
                    f"{url}/{payload['preview_id']}/generate",
                    json={"reviewed": True},
                )
                self.assertEqual(generated.status_code, 200, generated.text)
                self.assertEqual(
                    generated_payloads[-1].get("source_language"),
                    expected_source,
                )
                self.assertEqual(
                    generated_payloads[-1].get("document_language"),
                    expected_document,
                )

    def test_page_fit_legacy_nested_language_change_survives_regenerate_reopen_download(self):
        preview_root = self.root / ".page-fit-previews"
        preview_root.mkdir()
        preview_context = {
            "source_language": "ES-mX",
            "document_language": "ES",
        }
        calls = []

        def preview_runner(store, profile_id, job_id, output_dir, target_pdf_pages):
            calls.append((profile_id, job_id, target_pdf_pages))
            preview_root.mkdir(parents=True, exist_ok=True)
            path = preview_root / f"legacy-flow-{len(calls)}.pdf"
            path.write_bytes(b"%PDF-1.7\nlegacy nested flow preview")
            return {
                "profile_version": store.profile(profile_id)["version"],
                "job_fingerprint": "f" * 64,
                "preview_pdf_path": str(path),
                "generation_context": {
                    "page_fit": {
                        "page_target": target_pdf_pages,
                        "page_count": target_pdf_pages,
                        "attempts": 1,
                        "measurement_available": True,
                        "target_met": True,
                        "reason": None,
                        "omitted_facts": [],
                    },
                    **preview_context,
                },
            }

        app = FastAPI()
        app.include_router(create_resume_page_fit_router(
            self.store, self.root, preview_runner=preview_runner,
        ))
        url = (
            f"/profiles/fixture/jobs/{self.job['id']}/resume-page-fit-previews"
        )
        with TestClient(app) as client:
            first_preview = client.post(url, json={"target_pdf_pages": 1})
            self.assertEqual(first_preview.status_code, 200, first_preview.text)
            first = first_preview.json()
            self.assertEqual(first["generation_context"]["source_language"], "es-mx")
            self.assertEqual(first["generation_context"]["document_language"], "es")
            first_pdf_url = first["preview_pdf_url"]
            first_pdf = client.get(first_pdf_url)
            self.assertEqual(first_pdf.status_code, 200, first_pdf.text)
            self.assertEqual(first_pdf.headers.get("content-language"), "es")

            preview_context.update({
                "source_language": "es-MX", "document_language": "EN",
            })
            second_preview = client.post(url, json={"target_pdf_pages": 1})
            self.assertEqual(second_preview.status_code, 200, second_preview.text)
            second = second_preview.json()
            self.assertEqual(second["generation_context"]["source_language"], "es-mx")
            self.assertEqual(second["generation_context"]["document_language"], "en")
            second_pdf = client.get(second["preview_pdf_url"])
            self.assertEqual(second_pdf.status_code, 200, second_pdf.text)
            self.assertEqual(second_pdf.headers.get("content-language"), "en")

            first_redownload = client.get(first_pdf_url)
            self.assertEqual(first_redownload.status_code, 200, first_redownload.text)
            self.assertEqual(first_redownload.headers.get("content-language"), "es")
            self.assertEqual(first_redownload.content, first_pdf.content)

            first_generate = client.post(
                f"{url}/{first['preview_id']}/generate",
                json={"reviewed": True},
            )
            self.assertEqual(first_generate.status_code, 200, first_generate.text)
            self.assertEqual(first_generate.json()["source_language"], "es-mx")
            self.assertEqual(first_generate.json()["document_language"], "es")
            application_id = first_generate.json()["application_id"]
            second_generate = client.post(
                f"{url}/{second['preview_id']}/generate",
                json={"reviewed": True},
            )
            self.assertEqual(second_generate.status_code, 200, second_generate.text)
            self.assertEqual(second_generate.json()["source_language"], "es-mx")
            self.assertEqual(second_generate.json()["document_language"], "en")

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_client = TestClient(create_app(
            reopened_store, self.origin, self.root, operation_mode="FIXTURE",
        ))
        self.addCleanup(reopened_client.close)
        documents = reopened_client.get(
            f"/profiles/fixture/applications/{application_id}/documents",
        )
        self.assertEqual(documents.status_code, 200, documents.text)
        rows = documents.json()["documents"]
        by_version = {}
        for row in rows:
            by_version.setdefault(row["version"], {})[row["kind"]] = row
        self.assertEqual(set(by_version), {1, 2})
        for version, output_language in ((1, "es"), (2, "en")):
            self.assertEqual(set(by_version[version]), {"resume", "cover-letter"})
            for row in by_version[version].values():
                with self.subTest(version=version, kind=row["kind"]):
                    context = row["generation_context"]
                    self.assertEqual(context["source_language"], "es-mx")
                    self.assertEqual(context["document_language"], output_language)
                    for file_format in ("txt", "docx", "pdf"):
                        download = reopened_client.get(
                            f"/profiles/fixture/documents/{row['id']}/{file_format}",
                        )
                        self.assert_export_language(download, output_language)
                    text = reopened_client.get(
                        f"/profiles/fixture/documents/{row['id']}/txt",
                    ).text
                    self.assertIn(MIXED_FACT, text)
                    self.assertIn(MIXED_NAME, text)
                    document = Document(io.BytesIO(reopened_client.get(
                        f"/profiles/fixture/documents/{row['id']}/docx",
                    ).content))
                    self.assertIn(
                        MIXED_FACT,
                        "\n".join(p.text for p in document.paragraphs),
                    )
                    self.assertIn(
                        MIXED_NAME,
                        "\n".join(p.text for p in document.paragraphs),
                    )
                    languages = {
                        run._element.rPr.find(qn("w:lang")).get(qn("w:val"))
                        for paragraph in document.paragraphs
                        for run in paragraph.runs
                        if run._element.rPr is not None
                        and run._element.rPr.find(qn("w:lang")) is not None
                    }
                    self.assertEqual(languages, {output_language})
                    pdf = PdfReader(io.BytesIO(reopened_client.get(
                        f"/profiles/fixture/documents/{row['id']}/pdf",
                    ).content))
                    self.assertEqual(
                        str(pdf.trailer["/Root"]["/Lang"]), output_language,
                    )
                    pdf_tokens = " ".join(
                        page.extract_text() or "" for page in pdf.pages
                    ).split()
                    normalized_pdf_tokens = [
                        token.rstrip(";.,") for token in pdf_tokens
                    ]
                    for token in MIXED_NAME.split() + MIXED_FACT.split():
                        self.assertIn(
                            token.rstrip(";.,"), normalized_pdf_tokens,
                        )


if __name__ == "__main__":
    unittest.main()
