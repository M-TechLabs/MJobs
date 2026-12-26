"""Optional explicit document languages persist on reviewed resume workspace exports."""
import io
import tempfile
import unittest
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader

from apps.api.resume_workspace_editor import create_resume_workspace_editor_router
from fixtures.mock_server import fixture_server
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.resume_templates import list_resume_templates
from services.documents.tailor import target_fingerprint
from tests.integration.test_spine import PROFILE


class ResumeWorkspaceDocumentLanguageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-resume-workspace-language-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.save_profile(dict(PROFILE, name="Ana Íñiguez", facts=[
            {
                "id": "fact-es", "text": "Administración de sistemas Linux.",
                "kind": "responsibility", "source": "fictional-test-profile",
                "verified": True, "user_approved": True, "confidence": 100,
            },
            {
                "id": "fact-skill", "text": "Soporte técnico bilingüe.",
                "kind": "skill", "source": "fictional-test-profile",
                "verified": True, "user_approved": True, "confidence": 100,
            },
        ]))
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
        self.job = self.store.jobs("fixture")[0]
        self.profile = self.store.profile("fixture")
        self.job_fingerprint = target_fingerprint(self.store.job(self.job["id"], "fixture"))
        self.template = next(
            row for row in list_resume_templates()
            if row["template_id"] == "verified-headings-v1"
        )
        self.sections = [
            {"section_id": "experience", "visible": True, "position": 0,
             "fact_ids": ["fact-es"]},
            {"section_id": "skill", "visible": True, "position": 1,
             "fact_ids": ["fact-skill"]},
        ]
        self.path = f"/profiles/fixture/jobs/{self.job['id']}/resume-workspace"
        app = FastAPI()
        app.include_router(create_resume_workspace_editor_router(self.store))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def preview_body(self, **overrides):
        body = {
            "template_id": self.template["template_id"],
            "sections": self.sections,
            "expected_profile_version": self.profile["version"],
            "expected_job_fingerprint": self.job_fingerprint,
            "expected_template_version": self.template["version"],
        }
        body.update(overrides)
        return body

    def save_body(self, preview, request_id, **overrides):
        body = {
            "expected_version": None,
            "profile_version": self.profile["version"],
            "job_fingerprint": self.job_fingerprint,
            "template_id": self.template["template_id"],
            "sections": self.sections,
            "preview_fingerprint": preview["preview_fingerprint"],
            "reviewed": True,
            "request_id": request_id,
        }
        body.update(overrides)
        return body

    def assert_document_language(self, client, version, language):
        docx_response = client.get(f"{self.path}/versions/{version}/docx")
        self.assertEqual(docx_response.status_code, 200, docx_response.text)
        document = Document(io.BytesIO(docx_response.content))
        docx_text = "\n".join(paragraph.text for paragraph in document.paragraphs)
        self.assertIn("Administración de sistemas Linux.", docx_text)
        self.assertIn("Soporte técnico bilingüe.", docx_text)
        runs = [run for paragraph in document.paragraphs for run in paragraph.runs]
        self.assertTrue(runs)
        for run in runs:
            marker = (run._element.rPr.find(qn("w:lang"))
                      if run._element.rPr is not None else None)
            if language is None:
                self.assertIsNone(marker)
            else:
                self.assertIsNotNone(marker)
                self.assertEqual(marker.get(qn("w:val")), language)

        pdf_response = client.get(f"{self.path}/versions/{version}/pdf")
        self.assertEqual(pdf_response.status_code, 200, pdf_response.text)
        reader = PdfReader(io.BytesIO(pdf_response.content))
        if language is None:
            self.assertNotIn("/Lang", reader.trailer["/Root"])
        else:
            self.assertEqual(str(reader.trailer["/Root"]["/Lang"]), language)
        pdf_text = " ".join(page.extract_text() or "" for page in reader.pages)
        self.assertIn("Administración de sistemas Linux.", pdf_text)

    def test_explicit_spanish_language_persists_across_reopen_and_tags_docx_and_pdf(self):
        preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language="es-MX", document_language="es"),
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_data = preview.json()
        self.assertEqual(preview_data["source_language"], "es-mx")
        self.assertEqual(preview_data["document_language"], "es")
        self.assertEqual(preview_data["source_refs"]["language"], {
            "source_language": "es-mx", "document_language": "es",
        })

        save_payload = self.save_body(
            preview_data, "spanish-language-save",
            source_language="es-MX", document_language="es",
        )
        saved = self.client.put(self.path, json=save_payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        revision = saved.json()["workspace_revision"]
        self.assertEqual(revision["source_language"], "es-mx")
        self.assertEqual(revision["document_language"], "es")

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_app = FastAPI()
        reopened_app.include_router(create_resume_workspace_editor_router(reopened_store))
        reopened_client = TestClient(reopened_app)
        self.addCleanup(reopened_client.close)

        history = reopened_client.get(self.path)
        self.assertEqual(history.status_code, 200, history.text)
        reopened_revision = history.json()["current"]
        self.assertEqual(reopened_revision["version"], revision["version"])
        self.assertEqual(reopened_revision["source_language"], "es-mx")
        self.assertEqual(reopened_revision["document_language"], "es")
        self.assert_document_language(reopened_client, revision["version"], "es")

        replay = reopened_client.put(self.path, json=save_payload)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["workspace_revision"]["source_language"], "es-mx")
        self.assertEqual(replay.json()["workspace_revision"]["document_language"], "es")

    def test_absent_language_metadata_keeps_prior_untagged_export_behavior(self):
        preview = self.client.post(self.path + "/preview", json=self.preview_body())
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_data = preview.json()
        self.assertNotIn("language", preview_data["source_refs"])
        self.assertNotIn("source_language", preview_data)
        self.assertNotIn("document_language", preview_data)

        saved = self.client.put(self.path, json=self.save_body(preview_data, "plain-language-save"))
        self.assertEqual(saved.status_code, 200, saved.text)
        revision = saved.json()["workspace_revision"]
        self.assertNotIn("source_language", revision)
        self.assertNotIn("document_language", revision)
        self.assert_document_language(self.client, revision["version"], None)

    def test_explicit_invalid_language_is_rejected_without_writing(self):
        for field, value in (
            ("source_language", "English"),
            ("document_language", "es_ES"),
            ("document_language", ""),
            ("source_language", 7),
        ):
            with self.subTest(field=field, value=value):
                response = self.client.post(
                    self.path + "/preview",
                    json=self.preview_body(**{field: value}),
                )
                self.assertEqual(response.status_code, 422, response.text)
        preview = self.client.post(self.path + "/preview", json=self.preview_body())
        self.assertEqual(preview.status_code, 200, preview.text)
        for field, value in (
            ("source_language", "English"),
            ("document_language", "es_ES"),
        ):
            with self.subTest(save_field=field, save_value=value):
                response = self.client.put(
                    self.path,
                    json=self.save_body(
                        preview.json(), f"invalid-{field}",
                        **{field: value},
                    ),
                )
                self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.store.count("resume_workspace_revisions"), 0)

    def test_explicit_language_change_requires_matching_reviewed_preview(self):
        preview = self.client.post(self.path + "/preview", json=self.preview_body())
        self.assertEqual(preview.status_code, 200, preview.text)
        mismatch = self.client.put(
            self.path,
            json=self.save_body(
                preview.json(), "mismatch-language-save",
                source_language="es-MX", document_language="es",
            ),
        )
        self.assertEqual(mismatch.status_code, 409, mismatch.text)
        self.assertEqual(
            mismatch.json()["detail"]["code"], "RESUME_WORKSPACE_PREVIEW_STALE",
        )
        spanish = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language="es-MX", document_language="es"),
        )
        self.assertEqual(spanish.status_code, 200, spanish.text)
        self.assertNotEqual(
            spanish.json()["preview_fingerprint"], preview.json()["preview_fingerprint"],
        )

    def test_only_document_language_tags_output_without_guessing_source_language(self):
        preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(document_language="es"),
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_data = preview.json()
        self.assertEqual(preview_data["document_language"], "es")
        self.assertNotIn("source_language", preview_data)
        saved = self.client.put(
            self.path,
            json=self.save_body(preview_data, "document-only-save", document_language="es"),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        revision = saved.json()["workspace_revision"]
        self.assertEqual(revision["document_language"], "es")
        self.assertNotIn("source_language", revision)
        self.assert_document_language(self.client, revision["version"], "es")


if __name__ == "__main__":
    unittest.main()
