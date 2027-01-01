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
    UploadStorageTimeout,
    read_resume,
    save_resume,
)

# The limit covers every storage call in a save, including the staged fsync.
# A tighter one can expire on a slow runner before the blocked link is reached.
LATE_LINK_TIMEOUT = 2.0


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

    def _blocked_first_chmod(self, release, entered, raise_on_release=False):
        original_chmod = uploads.os.chmod

        def blocked_chmod(path, mode, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                release.wait(30)
                if raise_on_release:
                    raise PermissionError("synthetic-private-chmod-path")
            return original_chmod(path, mode, *args, **kwargs)

        return blocked_chmod

    def _tracked_cleanup(self, finished, calls):
        original_cleanup = uploads._remove_uncommitted_destination

        def tracked(*args, **kwargs):
            try:
                return original_cleanup(*args, **kwargs)
            finally:
                calls.append(True)
                finished.set()

        return tracked

    def _save_args(self):
        return (
            self.output_dir, "profile-a", "resume.txt", "text/plain",
            b"synthetic resume bytes",
        )

    def test_timed_out_chmod_late_cleanup_preserves_committed_retry(self):
        release = threading.Event()
        entered = threading.Event()
        cleanup_finished = threading.Event()
        cleanup_calls = []
        try:
            with patch.object(uploads, "FILESYSTEM_TIMEOUT_SECONDS", LATE_LINK_TIMEOUT), \
                    patch.object(uploads.os, "chmod",
                                 self._blocked_first_chmod(release, entered)), \
                    patch.object(uploads, "_remove_uncommitted_destination",
                                 self._tracked_cleanup(cleanup_finished, cleanup_calls)):
                with self.assertRaises(UploadStorageTimeout) as failure:
                    save_resume(self.store, *self._save_args())
                self.assertEqual(failure.exception.code, "UPLOAD_STORAGE_TIMEOUT")
                self.assertTrue(entered.wait(10))
                saved = save_resume(self.store, *self._save_args())
                record, data = read_resume(
                    self.store, self.output_dir, "profile-a", saved["id"],
                )
                self.assertEqual(record["id"], saved["id"])
                self.assertEqual(data, b"synthetic resume bytes")
                release.set()
                self.assertTrue(cleanup_finished.wait(10))
            self.assertEqual(cleanup_calls, [True])
            destination = self.output_dir / "uploads" / f"{saved['id']}.txt"
            self.assertTrue(destination.is_file())
            record, data = read_resume(
                self.store, self.output_dir, "profile-a", saved["id"],
            )
            self.assertEqual(record["id"], saved["id"])
            self.assertEqual(data, b"synthetic resume bytes")
        finally:
            release.set()

    def test_timed_out_link_late_cleanup_preserves_committed_retry(self):
        release = threading.Event()
        entered = threading.Event()
        cleanup_finished = threading.Event()
        cleanup_calls = []
        original_link = uploads.os.link

        def blocked_link(src, dst, *args, **kwargs):
            if not entered.is_set():
                result = original_link(src, dst, *args, **kwargs)
                entered.set()
                release.wait(30)
                return result
            return original_link(src, dst, *args, **kwargs)

        try:
            with patch.object(uploads, "FILESYSTEM_TIMEOUT_SECONDS", LATE_LINK_TIMEOUT), \
                    patch.object(uploads.os, "link", blocked_link), \
                    patch.object(uploads, "_remove_uncommitted_destination",
                                 self._tracked_cleanup(cleanup_finished, cleanup_calls)):
                with self.assertRaises(UploadStorageTimeout) as failure:
                    save_resume(self.store, *self._save_args())
                self.assertEqual(failure.exception.code, "UPLOAD_STORAGE_TIMEOUT")
                self.assertTrue(entered.wait(10))
                saved = save_resume(self.store, *self._save_args())
                release.set()
                self.assertTrue(cleanup_finished.wait(10))
            self.assertEqual(cleanup_calls, [True])
            destination = self.output_dir / "uploads" / f"{saved['id']}.txt"
            self.assertTrue(destination.is_file())
            record, data = read_resume(
                self.store, self.output_dir, "profile-a", saved["id"],
            )
            self.assertEqual(record["id"], saved["id"])
            self.assertEqual(data, b"synthetic resume bytes")
        finally:
            release.set()

    def test_timed_out_chmod_late_error_preserves_committed_retry(self):
        release = threading.Event()
        entered = threading.Event()
        cleanup_finished = threading.Event()
        cleanup_calls = []
        try:
            with patch.object(uploads, "FILESYSTEM_TIMEOUT_SECONDS", LATE_LINK_TIMEOUT), \
                    patch.object(uploads.os, "chmod",
                                 self._blocked_first_chmod(
                                     release, entered, raise_on_release=True)), \
                    patch.object(uploads, "_remove_uncommitted_destination",
                                 self._tracked_cleanup(cleanup_finished, cleanup_calls)):
                with self.assertRaises(UploadStorageTimeout):
                    save_resume(self.store, *self._save_args())
                self.assertTrue(entered.wait(10))
                saved = save_resume(self.store, *self._save_args())
                release.set()
                self.assertTrue(cleanup_finished.wait(10))
            self.assertEqual(cleanup_calls, [True])
            record, data = read_resume(
                self.store, self.output_dir, "profile-a", saved["id"],
            )
            self.assertEqual(record["id"], saved["id"])
            self.assertEqual(data, b"synthetic resume bytes")
        finally:
            release.set()

    def test_timed_out_chmod_without_retry_removes_uncommitted_destination(self):
        release = threading.Event()
        entered = threading.Event()
        cleanup_finished = threading.Event()
        cleanup_calls = []
        try:
            with patch.object(uploads, "FILESYSTEM_TIMEOUT_SECONDS", LATE_LINK_TIMEOUT), \
                    patch.object(uploads.os, "chmod",
                                 self._blocked_first_chmod(release, entered)), \
                    patch.object(uploads, "_remove_uncommitted_destination",
                                 self._tracked_cleanup(cleanup_finished, cleanup_calls)):
                with self.assertRaises(UploadStorageTimeout):
                    save_resume(self.store, *self._save_args())
                self.assertTrue(entered.wait(10))
                uploads_dir = self.output_dir / "uploads"
                destinations = [path for path in uploads_dir.iterdir()
                                if not path.name.startswith(".upload-")]
                self.assertEqual(len(destinations), 1)
                self.assertEqual(self.store.count("uploaded_resumes"), 0)
                release.set()
                self.assertTrue(cleanup_finished.wait(10))
            self.assertEqual(cleanup_calls, [True])
            self.assertEqual([path for path in uploads_dir.iterdir()
                              if not path.name.startswith(".upload-")], [])
            self.assertEqual(list(uploads_dir.glob(".upload-*")), [])
        finally:
            release.set()

    def test_synchronous_chmod_failure_removes_uncommitted_destination(self):
        def failing_chmod(path, mode, *args, **kwargs):
            raise PermissionError("synthetic-private-chmod-path")

        with patch.object(uploads.os, "chmod", failing_chmod):
            with self.assertRaisesRegex(
                    UploadIntegrityError,
                    "^Uploaded resume storage path is unavailable or unsafe$"):
                save_resume(self.store, *self._save_args())
        self.assertEqual(self.store.count("uploaded_resumes"), 0)
        uploads_dir = self.output_dir / "uploads"
        self.assertEqual(list(uploads_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
