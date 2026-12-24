"""Unit coverage for the real worker PDF/document proof used by cli.mock_e2e."""
from hashlib import sha256
from io import BytesIO
import unittest

from docx import Document
from reportlab.pdfgen import canvas

from cli.mock_e2e import DOCUMENT_FORMATS, DOCUMENT_KINDS, verify_generated_documents


def _pdf_bytes(text):
    buffer = BytesIO()
    document = canvas.Canvas(buffer)
    document.setFont("Helvetica", 12)
    document.drawString(72, 720, text)
    document.showPage()
    document.save()
    return buffer.getvalue()


def _docx_bytes(text):
    document = Document()
    document.add_paragraph(text)
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class _Response:
    def __init__(self, content):
        self.content = content

    def raise_for_status(self):
        return None


class _FakeClient:
    def __init__(self, files):
        self.files = files

    def get(self, path):
        return _Response(self.files[path])


def _fixture(profile_id="fixture", application_id="app", texts=None):
    texts = texts or {kind: "Python SQL" for kind in DOCUMENT_KINDS}
    documents = []
    files = {}
    for kind in DOCUMENT_KINDS:
        document_id = kind + "-doc"
        contents = {
            "pdf": _pdf_bytes(texts[kind]),
            "docx": _docx_bytes(texts[kind]),
            "txt": texts[kind].encode("utf-8"),
        }
        documents.append({
            "id": document_id,
            "application_id": application_id,
            "profile_id": profile_id,
            "kind": kind,
            "version": 1,
            "files": {fmt: kind + "." + fmt for fmt in DOCUMENT_FORMATS},
            "sha256": {fmt: sha256(data).hexdigest() for fmt, data in contents.items()},
            "preview_error": None,
            "avoid_list_error": None,
            "missing_fact_ids": [],
        })
        for fmt, data in contents.items():
            files[f"/profiles/{profile_id}/documents/{document_id}/{fmt}"] = data
    return documents, files


class MockE2EDocuments193Tests(unittest.TestCase):
    def test_verified_artifacts_return_hash_and_pdf_page_summary(self):
        documents, files = _fixture()
        summaries = verify_generated_documents(
            _FakeClient(files), "fixture", "app", documents)
        self.assertEqual([row["kind"] for row in summaries], list(DOCUMENT_KINDS))
        for row in summaries:
            self.assertEqual(row["pdf_pages"], 1)
            self.assertEqual(set(row["sha256"]), set(DOCUMENT_FORMATS))
            self.assertTrue(all(size > 0 for size in row["bytes"].values()))

    def test_tampered_download_bytes_fail_hash_check(self):
        documents, files = _fixture()
        path = "/profiles/fixture/documents/resume-doc/pdf"
        files[path] = files[path] + b"tampered"
        with self.assertRaisesRegex(RuntimeError, "hash does not match"):
            verify_generated_documents(_FakeClient(files), "fixture", "app", documents)

    def test_missing_approved_fact_in_any_format_fails(self):
        documents, files = _fixture(texts={"cover-letter": "Python", "resume": "Python SQL"})
        with self.assertRaisesRegex(RuntimeError, "lacks approved fact SQL"):
            verify_generated_documents(_FakeClient(files), "fixture", "app", documents)

    def test_unapproved_fact_in_rendered_output_fails(self):
        documents, files = _fixture(
            texts={"cover-letter": "Python SQL AWS Lambda", "resume": "Python SQL"})
        with self.assertRaisesRegex(RuntimeError, "unapproved fact"):
            verify_generated_documents(_FakeClient(files), "fixture", "app", documents)

    def test_missing_rendered_format_fails(self):
        documents, files = _fixture()
        del documents[1]["files"]["txt"]
        with self.assertRaisesRegex(RuntimeError, "lacks a rendered format"):
            verify_generated_documents(_FakeClient(files), "fixture", "app", documents)

    def test_missing_document_kind_fails(self):
        documents, files = _fixture()
        with self.assertRaisesRegex(RuntimeError, "exactly one resume and one cover-letter"):
            verify_generated_documents(_FakeClient(files), "fixture", "app", documents[:1])

    def test_foreign_application_ownership_fails(self):
        documents, files = _fixture()
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            verify_generated_documents(_FakeClient(files), "fixture", "other-app", documents)


if __name__ == "__main__":
    unittest.main()
