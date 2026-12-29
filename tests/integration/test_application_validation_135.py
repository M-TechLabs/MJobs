"""MJ-REQ-135: stored cover-letter validation before automatic mock use."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from docx import Document
import httpx
from sqlalchemy import func, select, update

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.errors import PreparationError
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from services.applications.run_requests import queue_mock_run
from workers.tasks import execute_operation


class ApplicationValidationCoverLetterTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def prepared(self, origin):
        discover(self.store, origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        return prepare(self.store, job["id"], "fixture", self.root)

    def cover_letter_row(self, application_id):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.documents).where(
                m.documents.c.application_id == application_id,
                m.documents.c.kind == "cover-letter",
                m.documents.c.version == self.store.application(application_id)["document_version"],
            )).mappings().one())

    def assert_stopped_before_browser(self, origin, application_id, expected_code):
        with patch("services.applications.mock_adapter.sync_playwright",
                   side_effect=AssertionError("browser must not launch")) as browser:
            with self.assertRaises(PreparationError) as error:
                apply_mock(self.store, application_id, origin, self.root, submit=True)
        self.assertEqual(error.exception.code, expected_code)
        browser.assert_not_called()
        application = self.store.application(application_id)
        self.assertEqual(application["state"], "REVIEW_REQUIRED")
        self.assertIn(expected_code, application["trace"])
        with self.store.engine.connect() as connection:
            attempts = connection.execute(select(func.count()).select_from(m.attempts).where(
                m.attempts.c.application_id == application_id)).scalar_one()
        self.assertEqual(attempts, 0)
        self.assertEqual(httpx.get(origin + "/ats/receipts/" + application_id).json(),
                         {"status": "not_found"})
        self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                         {"review": 0, "submit": 0})

    def test_prepared_cover_letter_passes_stored_validation(self):
        from services.documents.validation import validate_stored_cover_letter

        with fixture_server() as origin:
            app_id = self.prepared(origin)
            row = self.cover_letter_row(app_id)
            application = self.store.application(app_id)
            profile = self.store.profile("fixture", application["profile_version"])
            paths = {ext: self.root / app_id / filename
                     for ext, filename in row["files"].items()}
            validate_stored_cover_letter(
                paths, profile, row["fact_ids"], row["template"],
                generation_context=row["generation_context"],
            )

    def test_hash_valid_unsupported_cover_letter_never_reaches_browser(self):
        with fixture_server() as origin:
            app_id = self.prepared(origin)
            row = self.cover_letter_row(app_id)
            path = self.root / app_id / row["files"]["docx"]
            document = Document(path)
            document.add_paragraph("Invented certification")
            document.save(path)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(sha256={
                    **row["sha256"],
                    "docx": hashlib.sha256(path.read_bytes()).hexdigest(),
                }))
            self.assert_stopped_before_browser(origin, app_id, "UNSUPPORTED_CLAIM")
            prepare(self.store, self.store.application(app_id)["job_id"], "fixture", self.root)
            application = self.store.application(app_id)
            self.assertEqual(application["state"], "PREPARED")
            self.assertEqual(application["document_version"], 2)

    def test_cover_letter_without_job_evidence_never_reaches_browser(self):
        with fixture_server() as origin:
            app_id = self.prepared(origin)
            row = self.cover_letter_row(app_id)
            context = dict(row["generation_context"])
            context.pop("job_snapshot", None)
            with self.store.engine.begin() as connection:
                connection.execute(update(m.documents).where(
                    m.documents.c.id == row["id"],
                ).values(generation_context=context))
            self.assert_stopped_before_browser(origin, app_id, "UNSUPPORTED_CLAIM")

    def test_unverified_resume_only_application_blocks_for_review_without_dead_letter(self):
        with fixture_server() as origin:
            discover(self.store, origin, "fixture")
            job = next(row for row in self.store.jobs() if row["requisition"] == "B")
            application_id = prepare(self.store, job["id"], "fixture", self.root)
            with self.store.engine.connect() as connection:
                kinds = set(connection.execute(select(m.documents.c.kind).where(
                    m.documents.c.application_id == application_id)).scalars())
            self.assertEqual(kinds, {"resume"})
            queued = queue_mock_run(
                self.store, "fixture", application_id,
                submit=True, request_id="resume-only-review",
            )
            with patch.dict(os.environ, {
                "MJOBS_DATABASE_URL": self.store.url,
                "MJOBS_MOCK_ORIGIN": origin,
                "MJOBS_OUTPUT_DIR": str(self.root),
                "MJOBS_OPERATION_MODE": "FIXTURE",
            }), patch("services.applications.mock_adapter.sync_playwright",
                      side_effect=AssertionError("browser must not launch")) as browser:
                result = execute_operation(queued["operation_id"])
            browser.assert_not_called()
            self.assertEqual(result["status"], "BLOCKED", result)
            self.assertEqual(result["failure"]["category"], "DOCUMENT_ERROR")
            application = self.store.application(application_id)
            self.assertEqual(application["state"], "REVIEW_REQUIRED")
            self.assertIn("COVER_LETTER_COMPANY_UNVERIFIED", application["trace"])
            with self.store.engine.connect() as connection:
                operation = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == queued["operation_id"])).mappings().one())
                attempts = connection.execute(select(func.count()).select_from(m.attempts).where(
                    m.attempts.c.application_id == application_id)).scalar_one()
            self.assertEqual(operation["state"], "BLOCKED")
            self.assertEqual(attempts, 0)
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + application_id).json(),
                             {"status": "not_found"})
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})


if __name__ == "__main__":
    unittest.main()
