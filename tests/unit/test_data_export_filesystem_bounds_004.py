"""MJ-REQ-004: data export filesystem reads stay bounded and fail closed."""
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.data_export import create_data_export_router
from services import data_export
from services.data_export import DataExportError, export_profile_backup
from services.documents import uploads
from tests.unit import test_data_export as fixtures


class DataExportFilesystemBoundsTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DataExportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.document = (self.fixture.output_dir
                         / "application-a" / "v1" / "1" / "resume.txt")

    def test_blocked_document_read_times_out_fail_closed(self):
        release = threading.Event()
        entered = threading.Event()
        original_open = Path.open

        def blocked_open(path, *args, **kwargs):
            if Path(path) == self.document.resolve():
                entered.set()
                release.wait(0.8)
            return original_open(path, *args, **kwargs)

        try:
            with patch.object(data_export, "FILESYSTEM_TIMEOUT_SECONDS", 0.15), \
                    patch.object(Path, "open", blocked_open):
                started = time.monotonic()
                with self.assertRaises(DataExportError) as failure:
                    export_profile_backup(
                        self.fixture.store, "profile-a",
                        output_dir=self.fixture.output_dir,
                    )
                elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 0.6)
            self.assertEqual(failure.exception.code, "EXPORT_TIMEOUT")
        finally:
            release.set()

    def test_blocked_upload_read_shares_the_export_deadline(self):
        release = threading.Event()
        entered = threading.Event()
        original = uploads._read_original_sync

        def blocked(*args, **kwargs):
            entered.set()
            release.wait(0.8)
            return original(*args, **kwargs)

        try:
            with patch.object(data_export, "FILESYSTEM_TIMEOUT_SECONDS", 0.15), \
                    patch.object(uploads, "_read_original_sync", blocked):
                started = time.monotonic()
                with self.assertRaises(DataExportError) as failure:
                    export_profile_backup(
                        self.fixture.store, "profile-a",
                        output_dir=self.fixture.output_dir,
                    )
                elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 0.6)
            self.assertEqual(failure.exception.code, "EXPORT_TIMEOUT")
        finally:
            release.set()

    def test_export_api_reports_a_bounded_timeout_without_exposing_details(self):
        app = FastAPI()
        app.include_router(create_data_export_router(
            self.fixture.store, output_dir=self.fixture.output_dir,
        ))
        client = TestClient(app)
        self.addCleanup(client.close)
        with patch.object(
                data_export, "export_profile_backup",
                side_effect=DataExportError("EXPORT_TIMEOUT")):
            response = client.get("/profiles/profile-a/exports/backup.json")
        self.assertEqual(response.status_code, 504)
        self.assertEqual(
            response.json(), {"detail": {"code": "DATA_EXPORT_TIMEOUT"}},
        )


if __name__ == "__main__":
    unittest.main()
