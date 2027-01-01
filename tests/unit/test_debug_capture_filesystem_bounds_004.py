"""MJ-REQ-004 bounded synchronous diagnostic/debug-capture filesystem work."""
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from services.applications import debug_capture
from services.applications.debug_capture import (
    DebugCaptureFilesystemTimeout,
    capture_browser_failure,
    prune_debug_captures,
)


class _Budget:
    def __init__(self, seconds):
        self.seconds = seconds
        self.started = time.monotonic()

    def __call__(self):
        return None

    def remaining_seconds(self):
        return max(0.0, self.seconds - (time.monotonic() - self.started))


def _capture(root, attempt_id, check=None):
    return capture_browser_failure(
        None, root, attempt_id=attempt_id, step="DETECT_FORM",
        configured_url="https://example.test/apply",
        error=RuntimeError("SYNTHETIC_PRIMARY_ERROR"), check=check,
    )


class DebugCaptureFilesystemBoundsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-debug-fs-bounds-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name) / "debug-captures"

    def _assert_bounded(self, started, limit=1.5):
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, limit, f"filesystem work blocked for {elapsed:.3f}s")

    def test_blocked_retention_delete_is_bounded(self):
        now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
        root = self.root
        root.mkdir(parents=True)
        child = root / ("a" * 32)
        child.mkdir()
        (child / "marker.txt").write_text("synthetic", encoding="utf-8")
        epoch = (now - timedelta(days=40)).timestamp()
        os.utime(child, (epoch, epoch))
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_rmtree = shutil.rmtree

        def stalled_rmtree(path, *args, **kwargs):
            entered.set()
            release.wait(10)
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(debug_capture.shutil, "rmtree", side_effect=stalled_rmtree):
            started = time.monotonic()
            with self.assertRaises(DebugCaptureFilesystemTimeout):
                prune_debug_captures(
                    root, now=now, deadline=time.monotonic() + 0.35,
                )
            self._assert_bounded(started)
            self.assertTrue(entered.wait(2), "retention delete stall was not entered")
            release.set()
            deadline = time.monotonic() + 2
            while child.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertFalse(child.exists(), "late owned delete did not finish")

    def test_blocked_capture_filesystem_phase_returns_none_and_is_bounded(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_ensure = debug_capture._ensure_capture_root

        def stalled_ensure(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_ensure(*args, **kwargs)

        with mock.patch.object(debug_capture, "_ensure_capture_root", side_effect=stalled_ensure):
            started = time.monotonic()
            result = _capture(self.root, "b" * 32, _Budget(0.4))
            self._assert_bounded(started)
        self.assertIsNone(result)
        self.assertTrue(entered.wait(2), "capture filesystem stall was not entered")
        self.assertFalse((self.root / ("b" * 32) / "metadata.json").exists())
        release.set()
        time.sleep(.05)
        self.assertFalse((self.root / ("b" * 32) / "metadata.json").exists())

    def test_late_metadata_publication_is_unpublished_after_timeout(self):
        entered, release, worker_done = (
            threading.Event(), threading.Event(), threading.Event(),
        )
        self.addCleanup(release.set)
        real_atomic_json = debug_capture._atomic_json

        def blocked_metadata(path, value):
            if Path(path).name != "metadata.json":
                return real_atomic_json(path, value)
            entered.set()
            release.wait(10)
            # Simulate a write that completes after the caller was released.
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text('{"late": true}\n', encoding="utf-8")
            worker_done.set()

        with mock.patch.object(debug_capture, "_atomic_json", side_effect=blocked_metadata):
            started = time.monotonic()
            result = _capture(self.root, "c" * 32, _Budget(0.7))
            self._assert_bounded(started, 1.5)
            self.assertIsNone(result)
            self.assertTrue(entered.wait(2), "metadata publication stall was not entered")
        release.set()
        self.assertTrue(worker_done.wait(2), "metadata writer did not finish")
        target = self.root / ("c" * 32)
        deadline = time.monotonic() + 2
        while target.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(target.exists(), "late publication left capture output")
        self.assertFalse((target / "metadata.json").exists(),
                         "late metadata publication must be removed")

    def test_blocked_cleanup_cannot_extend_capture_past_cleanup_bound(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real_rmtree = shutil.rmtree

        def stalled_rmtree(path, *args, **kwargs):
            entered.set()
            release.wait(10)
            return real_rmtree(path, *args, **kwargs)

        with mock.patch.object(debug_capture, "_atomic_json", side_effect=OSError("synthetic")), \
                mock.patch.object(debug_capture.shutil, "rmtree", side_effect=stalled_rmtree):
            started = time.monotonic()
            result = _capture(self.root, "d" * 32, _Budget(0.7))
            self._assert_bounded(started, 1.5)
        self.assertIsNone(result)
        self.assertTrue(entered.wait(2), "cleanup stall was not entered")
        release.set()
        target = self.root / ("d" * 32)
        deadline = time.monotonic() + 2
        while target.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(target.exists(), "late cleanup did not complete")

    def test_tree_limit_stops_consuming_the_directory_iterator(self):
        child = mock.Mock()
        child.is_symlink.return_value = True
        consumed = []

        def children():
            for index in range(10_000):
                consumed.append(index)
                yield child

        with mock.patch.object(debug_capture, "_restrict_capture_directory"), \
                mock.patch.object(os, "scandir") as scan:
            scan.return_value.__enter__.return_value = children()
            with self.assertRaises(debug_capture.DebugCaptureFilesystemLimit):
                debug_capture._restrict_existing_capture_tree(self.root)
        self.assertLessEqual(len(consumed), debug_capture.MAX_FILESYSTEM_TREE_ENTRIES)

    def test_screenshot_bytes_written_off_browser_thread_under_capture_deadline(self):
        page = mock.Mock(url="https://example.test/apply")
        owner = threading.get_ident()
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        threads = []

        def screenshot(**kwargs):
            threads.append(threading.get_ident())
            return b"synthetic-redacted"

        def stalled_write(*args):
            threads.append(threading.get_ident())
            entered.set()
            release.wait(5)
            finished.set()
            raise OSError("synthetic write failure")

        page.screenshot.side_effect = screenshot
        with mock.patch.object(debug_capture, "_write_screenshot", stalled_write):
            started = time.monotonic()
            try:
                result = capture_browser_failure(
                    page, self.root, attempt_id="9" * 32, step="DETECT_FORM",
                    configured_url=page.url, error=RuntimeError("synthetic"), check=_Budget(.7),
                )
                self._assert_bounded(started, 1.15)
                self.assertIsNone(result)
                self.assertTrue(entered.is_set())
                self.assertNotIn("path", page.screenshot.call_args.kwargs)
                self.assertEqual(threads[0], owner)
                self.assertNotEqual(threads[1], owner)
            finally:
                release.set()
            self.assertTrue(finished.wait(2))
        self.assertFalse((self.root / ("9" * 32) / "metadata.json").exists())

    def test_existing_tree_migration_entry_cap_fails_closed_without_data_loss(self):
        self.root.mkdir(parents=True)
        markers = []
        for index in range(5):
            child = self.root / f"{index:032x}"
            child.mkdir()
            marker = child / "metadata.json"
            marker.write_text("preserve", encoding="utf-8")
            markers.append(marker)
        with mock.patch.object(debug_capture, "MAX_FILESYSTEM_TREE_ENTRIES", 4):
            result = _capture(self.root, "e" * 32)
        self.assertIsNone(result)
        self.assertFalse((self.root / ("e" * 32)).exists())
        for marker in markers:
            self.assertEqual(marker.read_text(encoding="utf-8"), "preserve")

    def test_retention_removal_budget_bounds_synchronous_deletes(self):
        now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
        self.root.mkdir(parents=True)
        children = []
        for index in range(5):
            child = self.root / f"{index:032x}"
            child.mkdir()
            epoch = (now - timedelta(days=40 + index)).timestamp()
            os.utime(child, (epoch, epoch))
            children.append(child)
        with mock.patch.object(debug_capture, "MAX_PRUNE_REMOVALS", 2):
            started = time.monotonic()
            removed = prune_debug_captures(self.root, now=now)
            self._assert_bounded(started, 0.5)
        self.assertEqual(len(removed), 2)
        self.assertEqual(sum(child.exists() for child in children), 3)

    def test_healthy_capture_remains_complete_and_prunable(self):
        now = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)
        target = _capture(self.root, "f" * 32)
        self.assertIsNotNone(target)
        self.assertTrue((target / "metadata.json").is_file())
        self.assertTrue((target / "dom.json").is_file())
        self.assertEqual(prune_debug_captures(self.root, now=now), [])


if __name__ == "__main__":
    unittest.main()
