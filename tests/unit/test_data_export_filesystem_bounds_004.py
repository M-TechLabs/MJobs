"""MJ-REQ-004: data export filesystem reads stay bounded and fail closed."""
import base64
import io
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.data_export import create_data_export_router
from packages.domain import filesystem_bounds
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
        exited = threading.Event()
        closed = threading.Event()

        def blocked_open(path, *args, **kwargs):
            if Path(path) == self.document.resolve():
                entered.set()
                release.wait(10)
                exited.set()
                class TrackedStream(io.BytesIO):
                    def close(stream):
                        try:
                            super().close()
                        finally:
                            closed.set()

                return TrackedStream(b"generated resume bytes")
            return original_open(path, *args, **kwargs)

        primary_error = None
        try:
            # Freeze only the deadline accounting clock, so slow setup cannot
            # consume the budget before the operation under test is reached.
            # The pool still waits against a real one-second timeout.
            clock = SimpleNamespace(monotonic=lambda: 1000.0)
            with patch.object(data_export, "time", clock), \
                    patch.object(filesystem_bounds, "time", clock), \
                    patch.object(data_export, "FILESYSTEM_TIMEOUT_SECONDS", 1.0), \
                    patch.object(filesystem_bounds._FILESYSTEM_POOL, "run",
                                 wraps=filesystem_bounds._FILESYSTEM_POOL.run) as run, \
                    patch.object(Path, "open", blocked_open):
                with self.assertRaises(DataExportError) as failure:
                    export_profile_backup(
                        self.fixture.store, "profile-a",
                        output_dir=self.fixture.output_dir,
                    )
            self.assertTrue(entered.is_set())
            self.assertFalse(exited.is_set(), "blocked read finished before timeout")
            self.assertEqual(run.call_args.args[1], 1.0)
            self.assertEqual(failure.exception.code, "EXPORT_TIMEOUT")
        except BaseException as error:
            primary_error = error
            raise
        finally:
            release.set()
            if entered.is_set():
                cleanup_error = None
                if not exited.wait(10):
                    cleanup_error = "blocked read did not exit"
                elif not closed.wait(10):
                    cleanup_error = "blocked read stream was not closed"
                if cleanup_error:
                    if primary_error is not None:
                        primary_error.add_note(f"Worker cleanup also failed: {cleanup_error}")
                    else:
                        self.fail(cleanup_error)

    def test_upload_does_not_start_when_shared_deadline_is_exhausted(self):
        now = [1000.0]
        clock = SimpleNamespace(monotonic=lambda: now[0])
        original_read_resume = uploads.read_resume

        def read_resume(*args, **kwargs):
            self.assertEqual(kwargs["deadline"], 1001.0)
            now[0] = 1001.0
            return original_read_resume(*args, **kwargs)

        with patch.object(data_export, "time", clock), \
                patch.object(filesystem_bounds, "time", clock), \
                patch.object(data_export, "FILESYSTEM_TIMEOUT_SECONDS", 1.0), \
                patch.object(uploads, "read_resume", read_resume), \
                patch.object(uploads, "_read_original_sync") as read:
            with self.assertRaises(DataExportError) as failure:
                export_profile_backup(
                    self.fixture.store, "profile-a", output_dir=self.fixture.output_dir,
                )
        self.assertEqual(failure.exception.code, "EXPORT_TIMEOUT")
        read.assert_not_called()

    def test_blocked_upload_read_shares_the_export_deadline(self):
        release = threading.Event()
        entered = threading.Event()
        exited = threading.Event()
        original_read_resume = uploads.read_resume
        deadlines = []
        now = [1000.0]

        def read_resume(*args, **kwargs):
            deadlines.append(kwargs["deadline"])
            now[0] = 1000.75
            return original_read_resume(*args, **kwargs)

        def blocked(*args, **kwargs):
            entered.set()
            release.wait(10)
            exited.set()
            return b"uploaded pdf bytes"

        primary_error = None
        try:
            clock = SimpleNamespace(monotonic=lambda: now[0])
            with patch.object(data_export, "time", clock), \
                    patch.object(filesystem_bounds, "time", clock), \
                    patch.object(data_export, "FILESYSTEM_TIMEOUT_SECONDS", 1.0), \
                    patch.object(filesystem_bounds._FILESYSTEM_POOL, "run",
                                 wraps=filesystem_bounds._FILESYSTEM_POOL.run) as run, \
                    patch.object(uploads, "read_resume", read_resume), \
                    patch.object(uploads, "_read_original_sync", blocked):
                with self.assertRaises(DataExportError) as failure:
                    export_profile_backup(
                        self.fixture.store, "profile-a",
                        output_dir=self.fixture.output_dir,
                    )
            self.assertTrue(entered.is_set())
            self.assertFalse(exited.is_set(), "blocked read finished before timeout")
            self.assertEqual(deadlines, [1001.0])
            self.assertEqual(run.call_args.args[1], 0.25)
            self.assertEqual(failure.exception.code, "EXPORT_TIMEOUT")
        except BaseException as error:
            primary_error = error
            raise
        finally:
            release.set()
            if entered.is_set():
                if not exited.wait(10):
                    cleanup_error = "blocked upload read did not exit"
                    if primary_error is not None:
                        primary_error.add_note(f"Worker cleanup also failed: {cleanup_error}")
                    else:
                        self.fail(cleanup_error)

    def test_backup_reads_back_fixture_document_and_upload_bytes(self):
        backup = export_profile_backup(
            self.fixture.store, "profile-a", output_dir=self.fixture.output_dir,
        )
        files = {item["id"]: item for item in backup["document_files"]}
        self.assertEqual(
            base64.b64decode(files["document-a"]["content_base64"]),
            b"generated resume bytes",
        )
        self.assertEqual(
            base64.b64decode(files["upload-a"]["content_base64"]),
            b"uploaded pdf bytes",
        )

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
