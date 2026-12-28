"""Optional explicit document languages persist on reviewed resume workspace exports."""
import io
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
import unicodedata

from docx import Document
from docx.oxml.ns import qn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import select

from apps.api.resume_workspace_editor import create_resume_workspace_editor_router
from fixtures.mock_server import fixture_server
from packages.persistence.resume_workspace import resume_workspace_revisions
from packages.persistence.store import Store
from services.discovery.pipeline import discover
from services.documents.resume_templates import list_resume_templates
from services.documents.tailor import target_fingerprint
from tests.integration.test_spine import PROFILE


class ResumeWorkspaceLanguageFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-resume-workspace-language-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = self.make_store()
        self.addCleanup(self.store.engine.dispose)
        self.store.bind_workspace_mode("FIXTURE")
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

    def make_store(self):
        store = Store(f"sqlite:///{(self.root / 'workspace.db').as_posix()}")
        store.migrate()
        return store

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


class ResumeWorkspaceDocumentLanguageTests(ResumeWorkspaceLanguageFixture):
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

    def test_reopened_spanish_document_can_be_edited_and_exported(self):
        languages = {"source_language": "es-MX", "document_language": "es"}
        preview = self.client.post(self.path + "/preview", json=self.preview_body(**languages))
        self.assertEqual(preview.status_code, 200, preview.text)
        saved = self.client.put(self.path, json=self.save_body(preview.json(), "initial-es", **languages))
        self.assertEqual(saved.status_code, 200, saved.text)

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        app = FastAPI()
        app.include_router(create_resume_workspace_editor_router(reopened_store))
        client = TestClient(app)
        self.addCleanup(client.close)
        current = client.get(self.path).json()["current"]
        self.assertEqual(current["source_language"], "es-mx")
        self.assertEqual(current["document_language"], "es")
        edited_sections = [dict(section) for section in reversed(self.sections)]
        for position, section in enumerate(edited_sections):
            section["position"] = position
        preview = client.post(self.path + "/preview", json=self.preview_body(
            sections=edited_sections, expected_workspace_version=current["version"], **languages,
        ))
        self.assertEqual(preview.status_code, 200, preview.text)
        edited = client.put(self.path, json=self.save_body(
            preview.json(), "edited-es", sections=edited_sections,
            expected_version=current["version"], **languages,
        ))
        self.assertEqual(edited.status_code, 200, edited.text)
        revision = edited.json()["workspace_revision"]
        self.assertEqual(revision["source_language"], "es-mx")
        self.assertEqual(revision["document_language"], "es")
        self.assert_document_language(client, revision["version"], "es")

    def test_reopened_unicode_docx_and_text_survive_pdf_font_failure(self):
        from unittest.mock import patch
        from services.documents.errors import PreparationError

        languages = {"source_language": "es-MX", "document_language": "es"}
        preview = self.client.post(self.path + "/preview", json=self.preview_body(**languages))
        self.assertEqual(preview.status_code, 200, preview.text)
        saved = self.client.put(self.path, json=self.save_body(preview.json(), "unicode-formats", **languages))
        self.assertEqual(saved.status_code, 200, saved.text)
        version = saved.json()["workspace_revision"]["version"]
        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        app = FastAPI()
        app.include_router(create_resume_workspace_editor_router(reopened_store))
        client = TestClient(app)
        self.addCleanup(client.close)
        with patch("services.documents.render.render_pdf", side_effect=PreparationError(
            "DOCUMENT_UNSUPPORTED_GLYPH", "font cannot render text"
        )):
            text = client.get(f"{self.path}/versions/{version}/txt")
            self.assertEqual(text.status_code, 200, text.text)
            self.assertIn("Administración de sistemas Linux.", text.text)
            docx = client.get(f"{self.path}/versions/{version}/docx")
            self.assertEqual(docx.status_code, 200, docx.text)
            document = Document(io.BytesIO(docx.content))
            self.assertIn("Administración de sistemas Linux.", "\n".join(p.text for p in document.paragraphs))
            pdf = client.get(f"{self.path}/versions/{version}/pdf")
            self.assertNotEqual(pdf.status_code, 200)

    def test_unreadable_format_reports_content_mismatch_and_other_formats_remain_available(self):
        from unittest.mock import patch
        from docx import Document as real_document

        languages = {"source_language": "es-MX", "document_language": "es"}
        preview = self.client.post(self.path + "/preview", json=self.preview_body(**languages))
        self.assertEqual(preview.status_code, 200, preview.text)
        saved = self.client.put(self.path, json=self.save_body(preview.json(), "read-error", **languages))
        self.assertEqual(saved.status_code, 200, saved.text)
        version = saved.json()["workspace_revision"]["version"]
        prefix = f"{self.path}/versions/{version}"
        with patch("pypdf.PdfReader", side_effect=ValueError("synthetic private PDF parse error")):
            response = self.client.get(prefix + "/pdf")
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json(), {"detail": {"code": "DOCUMENT_CONTENT_MISMATCH"}})
            self.assertEqual(self.client.get(prefix + "/txt").status_code, 200)
            self.assertEqual(self.client.get(prefix + "/docx").status_code, 200)
        def docx_read_error(path=None):
            if path is not None:
                raise ValueError("synthetic private DOCX parse error")
            return real_document()
        with patch("docx.Document", side_effect=docx_read_error):
            response = self.client.get(prefix + "/docx")
            self.assertEqual(response.status_code, 500)
            self.assertEqual(response.json(), {"detail": {"code": "DOCUMENT_CONTENT_MISMATCH"}})
            self.assertEqual(self.client.get(prefix + "/txt").status_code, 200)
            self.assertEqual(self.client.get(prefix + "/pdf").status_code, 200)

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

    def test_language_tags_are_bounded_to_the_readback_length_without_writing(self):
        maximum = "en" + "-aa" * 18 + "-bbb" * 2
        overlong = "es" + "-ab" * 21
        self.assertEqual(len(maximum), 64)
        self.assertEqual(len(overlong), 65)
        accepted = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language=maximum, document_language="es"),
        )
        self.assertEqual(accepted.status_code, 200, accepted.text)
        self.assertEqual(accepted.json()["source_language"], maximum)
        for field, value in (
            ("source_language", overlong),
            ("document_language", overlong),
        ):
            with self.subTest(preview_field=field):
                response = self.client.post(
                    self.path + "/preview",
                    json=self.preview_body(**{field: value}),
                )
                self.assertEqual(response.status_code, 422, response.text)
        preview = self.client.post(self.path + "/preview", json=self.preview_body())
        self.assertEqual(preview.status_code, 200, preview.text)
        for field, value in (
            ("source_language", overlong),
            ("document_language", overlong),
        ):
            with self.subTest(save_field=field):
                response = self.client.put(
                    self.path,
                    json=self.save_body(
                        preview.json(), f"overlong-{field}", **{field: value},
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

    def test_mixed_normalization_source_text_and_explicit_tags_survive_export_reopen(self):
        mixed_name = "Ana " + unicodedata.normalize("NFD", "Íñiguez")
        mixed_fact = (
            "Administraci" + unicodedata.normalize("NFD", "ón")
            + " de sistemas Linux; " + unicodedata.normalize("NFD", "Ñandú")
            + " y " + unicodedata.normalize("NFC", "Compañía")
        )
        self.assertFalse(unicodedata.is_normalized("NFC", mixed_fact))
        self.assertFalse(unicodedata.is_normalized("NFD", mixed_fact))
        profile = self.store.profile("fixture")
        profile["name"] = mixed_name
        profile["facts"] = [
            {
                "id": fact["fact_id"],
                "kind": fact["kind"],
                "text": mixed_fact if fact["fact_id"] == "fact-es" else fact["text"],
                "source": fact["source"],
                "verified": fact["verified"],
                "user_approved": fact["user_approved"],
                "confidence": fact["confidence"],
            }
            for fact in profile["facts"]
        ]
        self.store.save_profile(profile)
        self.profile = self.store.profile("fixture")

        preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language="es-MX", document_language="es"),
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_data = preview.json()
        self.assertIn(mixed_fact, preview_data["rendered_text"])
        self.assertIn(mixed_name, preview_data["rendered_text"])
        self.assertNotIn(
            unicodedata.normalize("NFC", mixed_fact), preview_data["rendered_text"],
        )
        self.assertEqual(preview_data["source_language"], "es-mx")
        self.assertEqual(preview_data["document_language"], "es")
        self.assertEqual(preview_data["source_refs"]["language"], {
            "source_language": "es-mx", "document_language": "es",
        })
        saved = self.client.put(
            self.path,
            json=self.save_body(
                preview_data, "mixed-normalization-save",
                source_language="es-MX", document_language="es",
            ),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        revision = saved.json()["workspace_revision"]
        version = revision["version"]
        expected = revision["rendered_text"]
        self.assertIn(mixed_fact, expected)
        self.assertIn(mixed_name, expected)
        before = {}
        for file_format in ("txt", "docx", "pdf"):
            downloaded = self.client.get(f"{self.path}/versions/{version}/{file_format}")
            self.assertEqual(downloaded.status_code, 200, downloaded.text)
            before[file_format] = downloaded.content
        self.assertEqual(before["txt"].decode("utf-8"), expected)
        document = Document(io.BytesIO(before["docx"]))
        self.assertEqual(
            [paragraph.text for paragraph in document.paragraphs], expected.splitlines(),
        )
        for paragraph in document.paragraphs:
            for run in paragraph.runs:
                language = run._element.rPr.find(qn("w:lang"))
                self.assertIsNotNone(language)
                self.assertEqual(language.get(qn("w:val")), "es")
        reader = PdfReader(io.BytesIO(before["pdf"]))
        self.assertEqual(str(reader.trailer["/Root"]["/Lang"]), "es")
        pdf_text = " ".join(page.extract_text() or "" for page in reader.pages)
        self.assertEqual(pdf_text.split(), expected.split())

        reopened_store = Store(self.store.url)
        self.addCleanup(reopened_store.engine.dispose)
        reopened_app = FastAPI()
        reopened_app.include_router(create_resume_workspace_editor_router(reopened_store))
        reopened_client = TestClient(reopened_app)
        self.addCleanup(reopened_client.close)
        history = reopened_client.get(self.path)
        self.assertEqual(history.status_code, 200, history.text)
        current = history.json()["current"]
        self.assertEqual(current["version"], version)
        self.assertEqual(current["source_language"], "es-mx")
        self.assertEqual(current["document_language"], "es")
        self.assertEqual(current["rendered_text"], expected)
        self.assertIn(mixed_fact, current["rendered_text"])
        self.assertIn(mixed_name, current["rendered_text"])
        txt = reopened_client.get(f"{self.path}/versions/{version}/txt")
        self.assertEqual(txt.status_code, 200, txt.text)
        self.assertEqual(txt.content, before["txt"])
        self.assertEqual(txt.content.decode("utf-8"), expected)
        docx = reopened_client.get(f"{self.path}/versions/{version}/docx")
        self.assertEqual(docx.status_code, 200, docx.text)
        document = Document(io.BytesIO(docx.content))
        self.assertEqual(
            [paragraph.text for paragraph in document.paragraphs], expected.splitlines(),
        )
        for paragraph in document.paragraphs:
            for run in paragraph.runs:
                language = run._element.rPr.find(qn("w:lang"))
                self.assertIsNotNone(language)
                self.assertEqual(language.get(qn("w:val")), "es")
        pdf = reopened_client.get(f"{self.path}/versions/{version}/pdf")
        self.assertEqual(pdf.status_code, 200, pdf.text)
        reader = PdfReader(io.BytesIO(pdf.content))
        self.assertEqual(str(reader.trailer["/Root"]["/Lang"]), "es")
        pdf_text = " ".join(page.extract_text() or "" for page in reader.pages)
        self.assertEqual(pdf_text.split(), expected.split())

    def test_changed_removed_and_added_language_with_same_request_id_conflict(self):
        spanish_preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language="es-MX", document_language="es"),
        )
        self.assertEqual(spanish_preview.status_code, 200, spanish_preview.text)
        spanish_data = spanish_preview.json()
        saved = self.client.put(
            self.path,
            json=self.save_body(
                spanish_data, "language-binding-save",
                source_language="es-MX", document_language="es",
            ),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.store.count("resume_workspace_revisions"), 1)
        for overrides in (
            {"source_language": "fr", "document_language": "es"},
            {"source_language": "es-MX", "document_language": "fr"},
        ):
            with self.subTest(changed=overrides):
                changed = self.client.put(
                    self.path,
                    json=self.save_body(
                        spanish_data, "language-binding-save", **overrides,
                    ),
                )
                self.assertEqual(changed.status_code, 409, changed.text)
                self.assertEqual(
                    changed.json()["detail"]["code"],
                    "RESUME_WORKSPACE_REQUEST_CONFLICT",
                )
                self.assertEqual(self.store.count("resume_workspace_revisions"), 1)
        removed = self.client.put(
            self.path,
            json=self.save_body(spanish_data, "language-binding-save"),
        )
        self.assertEqual(removed.status_code, 409, removed.text)
        self.assertEqual(
            removed.json()["detail"]["code"], "RESUME_WORKSPACE_REQUEST_CONFLICT",
        )
        self.assertEqual(self.store.count("resume_workspace_revisions"), 1)

        plain_preview = self.client.post(self.path + "/preview", json=self.preview_body())
        self.assertEqual(plain_preview.status_code, 200, plain_preview.text)
        plain_saved = self.client.put(
            self.path,
            json=self.save_body(
                plain_preview.json(), "legacy-binding-save", expected_version=1,
            ),
        )
        self.assertEqual(plain_saved.status_code, 200, plain_saved.text)
        self.assertEqual(self.store.count("resume_workspace_revisions"), 2)
        added = self.client.put(
            self.path,
            json=self.save_body(
                plain_preview.json(), "legacy-binding-save",
                expected_version=1,
                source_language="es-MX", document_language="es",
            ),
        )
        self.assertEqual(added.status_code, 409, added.text)
        self.assertEqual(
            added.json()["detail"]["code"], "RESUME_WORKSPACE_REQUEST_CONFLICT",
        )
        self.assertEqual(self.store.count("resume_workspace_revisions"), 2)

    def test_same_language_case_normalized_replay_is_idempotent(self):
        preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language="ES-mx", document_language="ES"),
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_data = preview.json()
        self.assertEqual(preview_data["source_language"], "es-mx")
        self.assertEqual(preview_data["document_language"], "es")
        saved = self.client.put(
            self.path,
            json=self.save_body(
                preview_data, "case-normalized-language-save",
                source_language="ES-mx", document_language="ES",
            ),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        original = saved.json()["workspace_revision"]
        replay = self.client.put(
            self.path,
            json=self.save_body(
                preview_data, "case-normalized-language-save",
                source_language="es-MX", document_language="es",
            ),
        )
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["workspace_revision"], original)
        self.assertEqual(self.store.count("resume_workspace_revisions"), 1)

    def test_unchanged_legacy_no_language_replay_keeps_fingerprint(self):
        preview = self.client.post(self.path + "/preview", json=self.preview_body())
        self.assertEqual(preview.status_code, 200, preview.text)
        preview_data = preview.json()
        save_body = self.save_body(preview_data, "legacy-fingerprint-control")
        saved = self.client.put(self.path, json=save_body)
        self.assertEqual(saved.status_code, 200, saved.text)
        revision = saved.json()["workspace_revision"]
        self.assertEqual(self.store.count("resume_workspace_revisions"), 1)

        legacy_payload = {
            "expected_version": None,
            "profile_version": self.profile["version"],
            "job_fingerprint": self.job_fingerprint,
            "template_id": self.template["template_id"],
            "sections": self.sections,
            "preview_fingerprint": preview_data["preview_fingerprint"],
        }
        legacy_fingerprint = hashlib.sha256(json.dumps(
            legacy_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        with self.store.engine.connect() as connection:
            stored = connection.execute(select(resume_workspace_revisions).where(
                resume_workspace_revisions.c.id == revision["id"],
            )).mappings().one()
        self.assertEqual(stored["payload_fingerprint"], legacy_fingerprint)
        replay = self.client.put(self.path, json=save_body)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(replay.json()["workspace_revision"], revision)
        self.assertEqual(self.store.count("resume_workspace_revisions"), 1)

    def test_old_client_untagged_successor_preserves_previous_tagged_revision(self):
        tagged_preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(source_language="es-MX", document_language="es"),
        )
        self.assertEqual(tagged_preview.status_code, 200, tagged_preview.text)
        tagged_save = self.client.put(
            self.path,
            json=self.save_body(
                tagged_preview.json(), "tagged-revision-before-old-client",
                source_language="es-MX", document_language="es",
            ),
        )
        self.assertEqual(tagged_save.status_code, 200, tagged_save.text)
        original = tagged_save.json()["workspace_revision"]
        self.assertEqual(original["version"], 1)

        successor_preview = self.client.post(
            self.path + "/preview",
            json=self.preview_body(expected_workspace_version=1),
        )
        self.assertEqual(successor_preview.status_code, 200, successor_preview.text)
        successor_data = successor_preview.json()
        self.assertNotIn("source_language", successor_data)
        self.assertNotIn("document_language", successor_data)
        successor_save = self.client.put(
            self.path,
            json=self.save_body(
                successor_data, "old-client-untagged-successor",
                expected_version=1,
            ),
        )
        self.assertEqual(successor_save.status_code, 200, successor_save.text)
        successor = successor_save.json()["workspace_revision"]
        self.assertEqual(successor["version"], 2)
        self.assertNotIn("source_language", successor)
        self.assertNotIn("document_language", successor)

        history = self.client.get(self.path)
        self.assertEqual(history.status_code, 200, history.text)
        versions = history.json()["versions"]
        self.assertEqual([row["version"] for row in versions], [1, 2])
        self.assertEqual(versions[0], original)
        self.assertEqual(versions[0]["source_language"], "es-mx")
        self.assertEqual(versions[0]["document_language"], "es")
        self.assert_document_language(self.client, 1, "es")
        self.assert_document_language(self.client, 2, None)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(os.environ.get("MJOBS_TEST_POSTGRES_URL"),
                     "NOT_RUN: guarded disposable PostgreSQL required")
class ResumeWorkspaceLanguagePostgresTests(ResumeWorkspaceDocumentLanguageTests):
    def make_store(self):
        from fixtures.postgres_ci_template import OwnedDatabaseTemplate
        pool = OwnedDatabaseTemplate(os.environ["MJOBS_TEST_POSTGRES_URL"])
        self.addCleanup(pool.close)
        _, url = pool.fresh()
        return Store(url)
