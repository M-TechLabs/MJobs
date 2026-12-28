"""MJ-REQ-004: uploaded resume storage operations are time bounded."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from packages.persistence.store import Store
from services.documents import uploads
from services.documents.uploads import (
    UploadIntegrityError,
    read_resume,
    save_resume,
)


class UploadFilesystemBoundsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-upload-bounds-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.output_dir = self.root / "output"
        self.output_dir.mkdir()
        self.store = Store(f"sqlite:///{(self.root / 'uploads.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.save_profile({
            "id": "profile-a", "name": "Synthetic A",
            "email": "a@example.test", "facts": [], "answers": [],
        })

    def test_blocked_upload_read_times_out_fail_closed(self):
        saved = save_resume(
            self.store, self.output_dir, "profile-a", "resume.txt",
            "text/plain", b"synthetic resume bytes",
        )
        release = threading.Event()
        original_fdopen = uploads.os.fdopen

        class BlockingStream:
            def __init__(self, stream):
                self._stream = stream

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self._stream.close()

            def read(self, size=-1):
                release.wait(0.8)
                return self._stream.read(size)

        def blocking_fdopen(*args, **kwargs):
            return BlockingStream(original_fdopen(*args, **kwargs))

        try:
            with patch.object(uploads, "FILESYSTEM_TIMEOUT_SECONDS", 0.15), \
                    patch.object(uploads.os, "fdopen", blocking_fdopen):
                started = time.monotonic()
                with self.assertRaises(UploadIntegrityError) as failure:
                    read_resume(
                        self.store, self.output_dir, "profile-a", saved["id"],
                    )
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.6)
            self.assertEqual(
                getattr(failure.exception, "code", None),
                "UPLOAD_STORAGE_TIMEOUT",
            )
        finally:
            release.set()

    def test_blocked_staging_write_times_out_and_late_temp_is_removed(self):
        release = threading.Event()
        original_fsync = uploads.os.fsync

        def blocked_fsync(fd):
            release.wait(0.8)
            return original_fsync(fd)

        try:
            with patch.object(uploads, "FILESYSTEM_TIMEOUT_SECONDS", 0.15), \
                    patch.object(uploads.os, "fsync", blocked_fsync):
                started = time.monotonic()
                with self.assertRaises(UploadIntegrityError) as failure:
                    save_resume(
                        self.store, self.output_dir, "profile-a", "resume.txt",
                        "text/plain", b"synthetic resume bytes",
                    )
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.6)
            self.assertEqual(
                getattr(failure.exception, "code", None),
                "UPLOAD_STORAGE_TIMEOUT",
            )
            self.assertEqual(self.store.count("uploaded_resumes"), 0)
            release.set()
            deadline = time.monotonic() + 2
            uploads_dir = self.output_dir / "uploads"
            while time.monotonic() < deadline:
                leftovers = list(uploads_dir.glob(".upload-*"))
                if not leftovers:
                    break
                time.sleep(0.02)
            self.assertEqual(list(uploads_dir.glob(".upload-*")), [])
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
