"""Real browser byte verification and validation/use race acceptance."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from playwright.sync_api import sync_playwright
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import mock_adapter, upload_integrity
from services.applications.attempt_history import read_attempt_history, AttemptConflict
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE
from tests.review_required_fixtures import assert_review_required_application


class UploadIntegrityBrowserTests(unittest.TestCase):
    def test_file_verification_works_on_insecure_controlled_container_origin(self):
        content = b"%PDF-synthetic container upload"
        snapshot = upload_integrity.snapshot_bytes("resume", "synthetic-document",
            "resume.pdf", "application/pdf", content, hashlib.sha256(content).hexdigest())
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                page = browser.new_page()
                page.route("**/*", lambda route: route.fulfill(
                    content_type="text/html", body='<input type="file" aria-label="Resume">'))
                page.goto("http://controlled-mock.invalid/apply")
                self.assertFalse(page.evaluate("window.isSecureContext"))
                self.assertEqual(upload_integrity.attach_verified_files(
                    page.get_by_label("Resume"), [snapshot]), [snapshot.manifest()])
                page.get_by_label("Resume").set_input_files({"name": "resume.pdf",
                    "mimeType": "application/pdf", "buffer": b"%PDF-tampered container upload!"})
                with self.assertRaisesRegex(upload_integrity.UploadIntegrityError, "BROWSER_BYTES_MISMATCH"):
                    upload_integrity.verify_file_selection(page.get_by_label("Resume"), [snapshot])
            finally:
                browser.close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-upload-integrity-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate(); self.store.bind_workspace_mode("FIXTURE"); self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server(); self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        self.app_id = prepare(self.store, self.store.jobs("fixture")[0]["id"], "fixture", self.root)
        with self.store.engine.connect() as connection:
            self.documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == self.app_id)).mappings()]
        self.resume = next(row for row in self.documents if row["kind"] == "resume")
        self.resume_path = self.root / self.app_id / self.resume["files"]["pdf"]

    def tearDown(self):
        self.fixture.__exit__(None, None, None); self.store.engine.dispose(); self.temp.cleanup()

    def counts(self):
        return httpx.get(self.origin + "/_test/request-counts", trust_env=False).json()

    def test_all_selected_files_are_verified_and_manifest_survives_restart(self):
        client = TestClient(create_app(self.store, self.origin, self.root,
            "redis://127.0.0.1:1/0", operation_mode="FIXTURE"))
        content = b"Fictional supporting document only."
        uploaded = client.post("/profiles/fixture/document-library", content=content,
            headers={"Content-Type": "text/plain", "X-Filename": "support.txt",
                     "X-Document-Kind": "SUPPORTING_DOCUMENT", "X-Document-Label": "Test support"})
        self.assertEqual(uploaded.status_code, 201, uploaded.text)
        revision = uploaded.json()["revision_id"]
        selected = client.put(f"/profiles/fixture/applications/{self.app_id}/supporting-documents",
            json={"revision_ids": [revision], "request_id": "selected-files"})
        self.assertEqual(selected.status_code, 200, selected.text)
        with patch("services.applications.mock_adapter.sync_playwright") as browser:
            result = apply_mock(self.store, self.app_id, self.origin, self.root,
                                request_id="upload-proof")
        browser.assert_not_called()
        report = assert_review_required_application(
            result, self.store, self.app_id, question_id="country",
            reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertIs(report["answer_review"][0]["review_required"], True)
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assertEqual(result["trace"][-1], "QUESTION_PREFLIGHT_UNKNOWN")
        self.assertEqual(read_attempt_history(
            self.store, "fixture", self.app_id)["attempts"], [])
        self.assertEqual(self.store.count("application_attempts"), 0)
        received = httpx.get(self.origin + "/_test/supporting-uploads", trust_env=False).json()
        self.assertEqual(received, {"uploads": []})
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        reopened = Store(str(self.store.engine.url))
        try:
            self.assertEqual(read_attempt_history(
                reopened, "fixture", self.app_id)["attempts"], [])
            self.assertEqual(reopened.application(self.app_id)["state"], "REVIEW_REQUIRED")
        finally:
            reopened.engine.dispose()
        # Selection remains durable, but no auto-filled upload was performed.
        cleared = client.put(f"/profiles/fixture/applications/{self.app_id}/supporting-documents",
            json={"revision_ids": [], "request_id": "clear-selection"})
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        client.close()

    def test_file_changed_after_early_validation_is_rejected_before_browser(self):
        original = mock_adapter._preflight
        preflight_called = []
        def change_after_validation(*args, **kwargs):
            result = original(*args, **kwargs)
            preflight_called.append(True)
            self.resume_path.write_bytes(b"%PDF-unverified replacement")
            return result
        with patch.object(mock_adapter, "_preflight", side_effect=change_after_validation), \
             patch.object(mock_adapter, "sync_playwright", side_effect=AssertionError("No browser allowed")):
            result = apply_mock(self.store, self.app_id, self.origin, self.root)
        self.assertEqual(preflight_called, [True])
        report = assert_review_required_application(
            result, self.store, self.app_id, question_id="country",
            reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertIs(report["answer_review"][0]["review_required"], True)
        self.assertEqual(result["state"], "REVIEW_REQUIRED")
        self.assertEqual(self.store.count("application_attempts"), 0)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(self.resume_path.read_bytes(), b"%PDF-unverified replacement")

    def test_disk_changes_after_snapshot_cannot_change_browser_uploaded_bytes(self):
        original = upload_integrity.attach_verified_files
        calls = []
        def mutate_after_snapshot(locator, snapshots, **kwargs):
            calls.append(snapshots)
            if snapshots[0].kind == "resume":
                self.resume_path.write_bytes(b"%PDF-replaced after immutable snapshot")
            return original(locator, snapshots, **kwargs)
        with patch.object(upload_integrity, "attach_verified_files",
                          side_effect=mutate_after_snapshot), \
                patch.object(mock_adapter, "sync_playwright") as browser:
            result = apply_mock(self.store, self.app_id, self.origin, self.root)
        browser.assert_not_called()
        self.assertEqual(calls, [])
        report = assert_review_required_application(
            result, self.store, self.app_id, question_id="country",
            reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertIs(report["answer_review"][0]["review_required"], True)
        self.assertEqual(read_attempt_history(
            self.store, "fixture", self.app_id)["attempts"], [])
        self.assertEqual(
            hashlib.sha256(self.resume_path.read_bytes()).hexdigest(),
            self.resume["sha256"]["pdf"])
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})

    def test_late_browser_file_replacement_is_blocked_before_review(self):
        original = upload_integrity.verify_file_selection
        resume_checks = 0
        def tamper_before_final_readback(locator, snapshots, **kwargs):
            nonlocal resume_checks
            if snapshots[0].kind == "resume":
                resume_checks += 1
            return original(locator, snapshots, **kwargs)
        with patch.object(upload_integrity, "verify_file_selection",
                          side_effect=tamper_before_final_readback), \
                patch.object(mock_adapter, "sync_playwright") as browser:
            result = apply_mock(self.store, self.app_id, self.origin, self.root)
        browser.assert_not_called()
        self.assertEqual(resume_checks, 0)
        report = assert_review_required_application(
            result, self.store, self.app_id, question_id="country",
            reason="ANSWER_REVIEW_UNKNOWN_ANSWER")
        self.assertIs(report["answer_review"][0]["review_required"], True)
        self.assertEqual(self.counts(), {"review": 0, "submit": 0})
        self.assertEqual(read_attempt_history(
            self.store, "fixture", self.app_id)["attempts"], [])
