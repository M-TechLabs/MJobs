"""MJ-REQ-004: OCR temporary storage operations stay bounded."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from fixtures.form_scans import custom_rendered_form
from fixtures.resume_scans import scanned_resume
from services.applications import form_ocr
from services.career_profile import ocr
from tests.unit.test_application_form_ocr import _tool_writing, _tsv

ELIGIBLE_ANALYSIS = {"status": "ANALYZED", "reason": None, "fields": []}


def blocked_write(target_name, release, entered, *, wait=0.8):
    original = Path.write_bytes

    def blocked(path, data):
        if path.name == target_name:
            entered.set()
            release.wait(wait)
        return original(path, data)

    return blocked


class OcrFilesystemBoundsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mjobs-ocr-bounds-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_resume_ocr_blocked_temp_write_is_bounded_and_cleans_up(self):
        release = threading.Event()
        entered = threading.Event()

        def tool(executable, args, timeout):
            if executable.endswith("pdftoppm"):
                prefix = Path(args[-1])
                Image.new("RGB", (100, 100), "white").save(str(prefix) + ".png")
            else:
                Path(args[1] + ".txt").write_text(
                    "Skills\nPython, SQL\nExperience\nEngineer 2020 - 2024",
                    encoding="utf-8",
                )

        try:
            with patch.object(tempfile, "tempdir", str(self.root)), \
                    patch.object(ocr, "STORAGE_TIMEOUT_SECONDS", 0.15), \
                    patch.object(ocr, "RESOURCE_LIMITS_AVAILABLE", True), \
                    patch.object(ocr.shutil, "which",
                                 side_effect=lambda name: "/fake/" + name), \
                    patch.object(ocr, "_run_tool", side_effect=tool), \
                    patch.object(Path, "write_bytes",
                                 blocked_write("source.pdf", release, entered)):
                started = time.monotonic()
                texts, warnings = ocr.ocr_pdf_pages(scanned_resume(mixed=True), [2])
                elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 0.6)
            self.assertEqual(texts, {})
            self.assertTrue(any("timed out" in warning.lower() for warning in warnings))
            release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and list(self.root.iterdir()):
                time.sleep(0.02)
            self.assertEqual(list(self.root.iterdir()), [])
        finally:
            release.set()

    def test_form_ocr_blocked_temp_write_returns_storage_timeout(self):
        release = threading.Event()
        entered = threading.Event()
        tsv = _tsv([[("Email", 95), ("address", 96)]])

        try:
            with patch.object(tempfile, "tempdir", str(self.root)), \
                    patch.object(form_ocr, "STORAGE_TIMEOUT_SECONDS", 0.15), \
                    patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", True), \
                    patch.object(form_ocr.shutil, "which",
                                 side_effect=lambda name: "/fake/" + name), \
                    patch.object(form_ocr, "_run_tool",
                                 side_effect=_tool_writing(tsv)), \
                    patch.object(Path, "write_bytes",
                                 blocked_write("form.png", release, entered)):
                started = time.monotonic()
                result = form_ocr.execute_form_ocr(
                    custom_rendered_form(),
                    analysis=ELIGIBLE_ANALYSIS,
                    provider_id="provider-a",
                    form_id="form-a",
                    observation_id="observation-a",
                    dom_available="ABSENT",
                    accessibility_available="ABSENT",
                    trusted_server_ocr_capability=True,
                )
                elapsed = time.monotonic() - started
            self.assertTrue(entered.is_set())
            self.assertLess(elapsed, 0.6)
            self.assertEqual(result["reason"], "OCR_STORAGE_TIMEOUT")
            release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and list(self.root.iterdir()):
                time.sleep(0.02)
            self.assertEqual(list(self.root.iterdir()), [])
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
