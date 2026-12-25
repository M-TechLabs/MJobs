"""Bounded local application-form OCR behind source-precedence eligibility."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from PIL import Image
from io import BytesIO

from fixtures.form_scans import custom_rendered_form
from services.applications import form_ocr
from services.applications.controlled_dry_run import ControlledDryRunError
from workers.operations import OperationCancelled
from workers.operations import OperationTimedOut


ELIGIBLE_ANALYSIS = {"status": "ANALYZED", "reason": None, "fields": []}
SAFE_FIELD = {
    "id": "email", "name": "email", "type": "email",
    "required": True, "review_reason": None,
}
STRUCTURED_ANALYSIS = {
    "status": "ANALYZED", "reason": None, "fields": [SAFE_FIELD],
}


def _tsv(lines):
    rows = ["\t".join(form_ocr._TSV_HEADER)]
    for line_no, words in enumerate(lines, start=1):
        for word_no, (word, confidence) in enumerate(words, start=1):
            rows.append(
                f"5\t1\t1\t1\t{line_no}\t{word_no}\t0\t0\t1\t1\t"
                f"{confidence}\t{word}"
            )
    return ("\n".join(rows) + "\n").encode("utf-8")


def _tool_writing(tsv, calls=None):
    def tool(executable, args, timeout, check=None):
        if calls is not None:
            calls.append((executable, list(args), timeout, check))
        Path(args[1] + ".tsv").write_bytes(tsv)
    return tool


def _png(width, height, color="white"):
    output = BytesIO()
    Image.new("RGB", (width, height), color).save(output, format="PNG")
    return output.getvalue()


class FakeChild:
    def __init__(self, returncode=0, hang=False):
        self.returncode = returncode
        self.hang = hang
        self.killed = False
        self.reaped = False
        self.wait_timeouts = []

    def poll(self):
        if self.hang and not self.killed:
            return None
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        self.reaped = True
        return self.returncode


class UnreapableChild(FakeChild):
    def __init__(self):
        super().__init__(hang=True)

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        raise subprocess.TimeoutExpired("fake-child", timeout)


class ApplicationFormOcrTests(unittest.TestCase):
    def execute(self, image=None, *, analysis=None, dom="ABSENT",
                accessibility="ABSENT", capability=True, check=None,
                provider_id="provider-a", form_id="form-a",
                observation_id="observation-a"):
        if image is None:
            image = custom_rendered_form()
        return form_ocr.execute_form_ocr(
            image,
            analysis=ELIGIBLE_ANALYSIS if analysis is None else analysis,
            provider_id=provider_id,
            form_id=form_id,
            observation_id=observation_id,
            dom_available=dom,
            accessibility_available=accessibility,
            trusted_server_ocr_capability=capability,
            check=check,
        )

    def backend(self):
        class Context:
            def __init__(self):
                self.which = patch.object(
                    form_ocr.shutil, "which",
                    side_effect=lambda name: "/fake/" + name,
                )
                self.limits = patch.object(
                    form_ocr, "RESOURCE_LIMITS_AVAILABLE", True,
                )

            def __enter__(self):
                self.limits.__enter__()
                self.which.__enter__()
                return self

            def __exit__(self, *args):
                self.which.__exit__(*args)
                self.limits.__exit__(*args)

        return Context()

    def test_local_capability_requires_linux_and_bundled_tesseract(self):
        forbidden = MockSideEffect(AssertionError("non-Linux must not probe tools"))
        with (
            patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", False),
            patch.object(form_ocr.shutil, "which", side_effect=forbidden),
        ):
            self.assertIs(form_ocr.local_form_ocr_capability(), False)
        with (
            patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", True),
            patch.object(form_ocr.shutil, "which", return_value=None),
        ):
            self.assertIs(form_ocr.local_form_ocr_capability(), False)
        with (
            patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", True),
            patch.object(form_ocr.shutil, "which", return_value="/usr/bin/tesseract"),
        ):
            self.assertIs(form_ocr.local_form_ocr_capability(), True)

    def successful_result(self, image=None):
        if image is None:
            image = custom_rendered_form()
        tsv = _tsv([[("Email", 95), ("address", 96)]])
        with self.backend(), patch.object(
            form_ocr, "_run_tool", side_effect=_tool_writing(tsv),
        ):
            return image, self.execute(image)

    def test_precedence_gate_blocks_ocr_without_backend_probe_or_process(self):
        cases = (
            (STRUCTURED_ANALYSIS, None, None, True, "SOURCE_DATA_AVAILABLE"),
            (STRUCTURED_ANALYSIS, "ABSENT", "ABSENT", True, "SOURCE_DATA_AVAILABLE"),
            (ELIGIBLE_ANALYSIS, None, "ABSENT", True, "MANUAL_REVIEW_REQUIRED"),
            (ELIGIBLE_ANALYSIS, "ABSENT", None, True, "MANUAL_REVIEW_REQUIRED"),
            (ELIGIBLE_ANALYSIS, "USABLE", "ABSENT", True, "SOURCE_DATA_AVAILABLE"),
            (ELIGIBLE_ANALYSIS, "ABSENT", "USABLE", True, "SOURCE_DATA_AVAILABLE"),
            ({"status": "REVIEW_REQUIRED", "reason": "CHALLENGE_PROTECTED",
              "fields": []}, "ABSENT", "ABSENT", True, "MANUAL_REVIEW_REQUIRED"),
            ({"status": "ANALYZED", "reason": None, "fields": [],
              "extra": True}, "ABSENT", "ABSENT", True, "MANUAL_REVIEW_REQUIRED"),
            ({"status": "ANALYZED", "reason": "lowercase",
              "fields": []}, "ABSENT", "ABSENT", True, "MANUAL_REVIEW_REQUIRED"),
            (ELIGIBLE_ANALYSIS, "ABSENT", "ABSENT", False, "MANUAL_REVIEW_REQUIRED"),
            (ELIGIBLE_ANALYSIS, "ABSENT", "ABSENT", None, "MANUAL_REVIEW_REQUIRED"),
            (ELIGIBLE_ANALYSIS, "ABSENT", "ABSENT", 1, "MANUAL_REVIEW_REQUIRED"),
            (ELIGIBLE_ANALYSIS, "ABSENT", "ABSENT", "true", "MANUAL_REVIEW_REQUIRED"),
        )
        forbidden = MockSideEffect(AssertionError("OCR must not run"))
        for index, (analysis, dom, accessibility, capability, expected) in enumerate(cases):
            with self.subTest(index=index, expected=expected):
                image = custom_rendered_form()
                with (
                    patch.object(form_ocr, "_run_tool", side_effect=forbidden),
                    patch.object(form_ocr.subprocess, "Popen", side_effect=forbidden),
                    patch.object(form_ocr.shutil, "which", side_effect=forbidden),
                ):
                    result = self.execute(
                        image, analysis=analysis, dom=dom,
                        accessibility=accessibility, capability=capability,
                    )
                self.assertEqual(result["status"], "REVIEW_REQUIRED")
                self.assertEqual(result["reason"], "OCR_PRECEDENCE_NOT_ELIGIBLE")
                self.assertEqual(result["source_precedence"], expected)
                self.assertFalse(result["invoked"])
                self.assertIsNone(result["engine"])
                self.assertIsNone(result["language"])
                self.assertIsNone(result["page_segmentation"])
                self.assertEqual(result["lines"], [])
                self.assertEqual(
                    result["input_sha256"],
                    hashlib.sha256(image).hexdigest(),
                )
                self.assertEqual(form_ocr.validate_form_ocr_result(result), result)

    def test_missing_backend_is_explicit_review_blocker_without_launch(self):
        forbidden = MockSideEffect(AssertionError("OCR tool must not launch"))
        with (
            patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", True),
            patch.object(form_ocr.shutil, "which", return_value=None),
            patch.object(form_ocr.subprocess, "Popen", side_effect=forbidden),
        ):
            result = self.execute()
        self.assertEqual(result["reason"], "OCR_BACKEND_UNAVAILABLE")
        self.assertFalse(result["invoked"])
        self.assertEqual(result["source_precedence"], "OCR_FALLBACK_ELIGIBLE")
        self.assertEqual(result["lines"], [])
        self.assertIsNone(result["confidence_min"])
        self.assertEqual(form_ocr.validate_form_ocr_result(result), result)

    def test_non_linux_runtime_is_explicit_review_blocker(self):
        forbidden = MockSideEffect(AssertionError("OCR backend must not be probed"))
        with (
            patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", False),
            patch.object(form_ocr.shutil, "which", side_effect=forbidden),
            patch.object(form_ocr.subprocess, "Popen", side_effect=forbidden),
        ):
            result = self.execute()
        self.assertEqual(result["reason"], "OCR_BACKEND_UNAVAILABLE")
        self.assertFalse(result["invoked"])
        self.assertEqual(result["lines"], [])

    def test_image_validation_rejects_invalid_and_oversized_inputs_without_tool(self):
        gif = BytesIO()
        Image.new("RGB", (40, 40), "white").save(gif, format="GIF")
        oversized_dimension = _png(form_ocr.MAX_IMAGE_DIMENSION + 1, 10)
        oversized_pixels = _png(form_ocr.MAX_IMAGE_DIMENSION, 1800)
        cases = (
            ("not-bytes", "OCR_IMAGE_INVALID"),
            (b"", "OCR_IMAGE_INVALID"),
            (b"x" * (form_ocr.MAX_IMAGE_BYTES + 1), "OCR_IMAGE_TOO_LARGE"),
            (b"not an image", "OCR_IMAGE_INVALID"),
            (gif.getvalue(), "OCR_IMAGE_INVALID"),
            (oversized_dimension, "OCR_IMAGE_INVALID"),
            (oversized_pixels, "OCR_IMAGE_INVALID"),
        )
        for index, (image, expected) in enumerate(cases):
            with self.subTest(index=index, expected=expected):
                forbidden = MockSideEffect(AssertionError("OCR tool must not run"))
                with self.backend(), patch.object(
                    form_ocr, "_run_tool", side_effect=forbidden,
                ), patch.object(form_ocr.subprocess, "Popen", side_effect=forbidden):
                    result = self.execute(image)
                self.assertEqual(result["reason"], expected)
                self.assertFalse(result["invoked"])
                self.assertEqual(result["lines"], [])
                self.assertEqual(form_ocr.validate_form_ocr_result(result), result)

    def test_busy_slot_returns_review_only_without_tool_and_releases_cleanly(self):
        forbidden = MockSideEffect(AssertionError("OCR tool must not run"))
        self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
        try:
            with self.backend(), patch.object(
                form_ocr, "_run_tool", side_effect=forbidden,
            ):
                result = self.execute()
        finally:
            form_ocr._SLOT.release()
        self.assertEqual(result["reason"], "OCR_BUSY")
        self.assertFalse(result["invoked"])
        self.assertEqual(result["lines"], [])
        self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
        form_ocr._SLOT.release()

    def test_success_parses_redacts_confidence_and_provenance_review_only(self):
        image = custom_rendered_form()
        tsv = _tsv([
            [("Email", 95), ("address", 96)],
            [("Contact", 94), ("applicant@example.invalid", 93)],
            [("Call", 92), ("+1", 91), ("415", 90), ("555", 90), ("0100", 90)],
            [("password:", 92), ("hunter2", 91)],
        ])
        calls = []
        with self.backend(), patch.object(
            form_ocr, "_run_tool", side_effect=_tool_writing(tsv, calls),
        ):
            result = self.execute(image)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        self.assertTrue(result["invoked"])
        self.assertEqual(result["source_precedence"], "OCR_FALLBACK_ELIGIBLE")
        self.assertEqual(result["engine"], "tesseract")
        self.assertEqual(result["language"], "eng")
        self.assertEqual(result["page_segmentation"], 6)
        self.assertEqual(result["input_sha256"], hashlib.sha256(image).hexdigest())
        self.assertEqual((result["image_width"], result["image_height"]), (1200, 720))
        self.assertEqual(result["line_count"], 4)
        self.assertEqual(result["word_count"], 11)
        self.assertEqual(result["confidence_min"], 90)
        self.assertGreaterEqual(result["confidence_mean"], 90)
        self.assertFalse(result["truncated"])
        self.assertTrue(result["redacted"])
        self.assertEqual(result["lines"][0], {"text": "Email address", "confidence": 95})
        serialized = json.dumps(result)
        for private in ("applicant@example.invalid", "415", "555", "0100", "hunter2"):
            self.assertNotIn(private, serialized)
        self.assertIn("[REDACTED]", serialized)
        self.assertNotIn("mjobs-form-ocr-", serialized)
        self.assertNotIn("/tmp", serialized)
        self.assertEqual(len(calls), 1)
        executable, args, timeout, check = calls[0]
        self.assertEqual(executable, "/fake/tesseract")
        self.assertIsNone(check)
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, form_ocr.PROCESS_TIMEOUT)
        self.assertEqual(args[2:], ["-l", "eng", "--psm", "6", "tsv"])
        self.assertFalse(Path(args[0]).exists(), "temporary OCR files leaked")
        self.assertEqual(form_ocr.validate_form_ocr_result(result), result)

    def test_uncertain_truncated_empty_and_invalid_outputs_require_review(self):
        image = _png(120, 80)
        with self.backend():
            with patch.object(
                form_ocr, "_run_tool",
                side_effect=_tool_writing(_tsv([[("Email", 45), ("address", 50)]])),
            ):
                low = self.execute(image)
            self.assertEqual(low["reason"], "OCR_TEXT_UNCERTAIN")
            self.assertEqual(low["confidence_min"], 45)
            self.assertTrue(low["lines"])
            self.assertEqual(form_ocr.validate_form_ocr_result(low), low)
            many_lines = [
                [(f"line{index}", 95)] for index in range(form_ocr.MAX_LINES + 2)
            ]
            with patch.object(
                form_ocr, "_run_tool", side_effect=_tool_writing(_tsv(many_lines)),
            ):
                truncated = self.execute(image)
            self.assertEqual(truncated["reason"], "OCR_TEXT_UNCERTAIN")
            self.assertTrue(truncated["truncated"])
            self.assertEqual(truncated["line_count"], form_ocr.MAX_LINES)
            self.assertEqual(len(truncated["lines"]), form_ocr.MAX_LINES)
            self.assertEqual(form_ocr.validate_form_ocr_result(truncated), truncated)
            with patch.object(
                form_ocr, "_run_tool",
                side_effect=_tool_writing(_tsv([[("x" * 300, 95)]])),
            ):
                cut_line = self.execute(image)
            self.assertEqual(cut_line["reason"], "OCR_TEXT_UNCERTAIN")
            self.assertTrue(cut_line["truncated"])
            self.assertEqual(len(cut_line["lines"][0]["text"]), form_ocr.MAX_LINE_CHARS)
            self.assertEqual(form_ocr.validate_form_ocr_result(cut_line), cut_line)
            blank = "\t".join(form_ocr._TSV_HEADER) + "\n1\t1\t0\t0\t0\t0\t0\t0\t120\t80\t-1\t\n"
            with patch.object(
                form_ocr, "_run_tool",
                side_effect=_tool_writing(blank.encode("utf-8")),
            ):
                empty = self.execute(image)
            self.assertEqual(empty["reason"], "OCR_TEXT_EMPTY")
            self.assertTrue(empty["invoked"])
            self.assertEqual(empty["lines"], [])
            self.assertIsNone(empty["confidence_min"])
            self.assertEqual(form_ocr.validate_form_ocr_result(empty), empty)
            with patch.object(
                form_ocr, "_run_tool",
                side_effect=_tool_writing(b"not a tesseract tsv"),
            ):
                invalid = self.execute(image)
            self.assertEqual(invalid["reason"], "OCR_OUTPUT_INVALID")
            self.assertTrue(invalid["invoked"])
            self.assertEqual(form_ocr.validate_form_ocr_result(invalid), invalid)

    def test_sanitize_strips_control_characters_before_collapsing_whitespace(self):
        cases = (
            ("\x01Email", "Email"),
            ("Email\x01", "Email"),
            ("\x1fFull\x7fname\x00", "Full name"),
            ("Email\x0baddress", "Email address"),
            ("\x7fEmail\x01address\x00", "Email address"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    form_ocr._sanitize_text(raw),
                    (expected, False, False),
                )
        image = _png(120, 80)
        tsv = _tsv([[("Email\x01", 96), ("address\x7f", 95)]])
        with self.backend(), patch.object(
            form_ocr, "_run_tool", side_effect=_tool_writing(tsv),
        ):
            result = self.execute(image)
        self.assertEqual(
            result["lines"],
            [{"text": "Email address", "confidence": 95}],
        )
        self.assertEqual(form_ocr.validate_form_ocr_result(result), result)
        self.assertNotIn("\x01", json.dumps(result))
        self.assertNotIn("\x7f", json.dumps(result))

    def test_bounded_tool_failures_become_fixed_review_reasons(self):
        image = _png(120, 80)
        failures = (
            (subprocess.TimeoutExpired("tesseract", 1), "OCR_TOOL_TIMEOUT"),
            (FileNotFoundError("PRIVATE_TOOL_PATH"), "OCR_TOOL_LAUNCH_FAILED"),
            (form_ocr.FormOcrToolFailure(7, 16384, True), "OCR_TOOL_FAILED"),
            (OSError("PRIVATE_STORAGE_PATH"), "OCR_STORAGE_UNAVAILABLE"),
            (ValueError("PRIVATE_OUTPUT"), "OCR_OUTPUT_INVALID"),
        )
        for index, (error, expected) in enumerate(failures):
            with self.subTest(index=index, expected=expected):
                with self.backend(), patch.object(
                    form_ocr, "_run_tool", side_effect=error,
                ):
                    result = self.execute(image)
                self.assertEqual(result["reason"], expected)
                self.assertEqual(result["status"], "REVIEW_REQUIRED")
                self.assertTrue(result["invoked"])
                self.assertEqual(result["lines"], [])
                serialized = json.dumps(result)
                self.assertNotIn("PRIVATE_", serialized)
                self.assertEqual(form_ocr.validate_form_ocr_result(result), result)
        with self.backend(), patch.object(form_ocr, "_run_tool"):
            missing = self.execute(image)
        self.assertEqual(missing["reason"], "OCR_OUTPUT_MISSING")
        self.assertTrue(missing["invoked"])
        self.assertEqual(form_ocr.validate_form_ocr_result(missing), missing)

    def test_check_control_exceptions_propagate_and_release_slot(self):
        tsv = _tsv([[("Email", 96)]])
        for error in (
            OperationTimedOut("OPERATION_TIMEOUT"),
            ControlledDryRunError("APPLICATION_AUTOMATION_PAUSED"),
        ):
            with self.subTest(error=type(error).__name__):
                checks = []

                def check():
                    checks.append(True)
                    if len(checks) == 3:
                        raise error

                def tool(executable, args, timeout, a_check=None):
                    Path(args[1] + ".tsv").write_bytes(tsv)
                    a_check()

                with self.backend(), patch.object(
                    form_ocr, "_run_tool", side_effect=tool,
                ):
                    with self.assertRaises(type(error)) as raised:
                        self.execute(check=check)
                self.assertIs(raised.exception, error)
                self.assertEqual(len(checks), 3)
                self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
                form_ocr._SLOT.release()

    def test_pre_launch_storage_failure_is_not_invoked_and_validates(self):
        image = _png(120, 80)
        forbidden = MockSideEffect(AssertionError("OCR tool must not launch"))
        for failure in ("tempdir", "write"):
            with self.subTest(failure=failure):
                patches = [
                    self.backend(),
                    patch.object(form_ocr, "_run_tool", side_effect=forbidden),
                ]
                if failure == "tempdir":
                    patches.append(patch.object(
                        form_ocr.tempfile, "TemporaryDirectory",
                        side_effect=OSError("synthetic storage failure"),
                    ))
                else:
                    patches.append(patch.object(
                        form_ocr.Path, "write_bytes",
                        side_effect=FileNotFoundError("synthetic write failure"),
                    ))
                with patches[0], patches[1], patches[2]:
                    result = self.execute(image)
                self.assertEqual(result["reason"], "OCR_STORAGE_UNAVAILABLE")
                self.assertFalse(result["invoked"])
                self.assertIsNone(result["engine"])
                self.assertIsNone(result["language"])
                self.assertIsNone(result["page_segmentation"])
                self.assertEqual(result["lines"], [])
                self.assertEqual(form_ocr.validate_form_ocr_result(result), result)
                self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
                form_ocr._SLOT.release()
                post_launch = copy.deepcopy(result)
                post_launch.update({
                    "invoked": True,
                    "engine": "tesseract",
                    "language": "eng",
                    "page_segmentation": 6,
                })
                self.assertEqual(
                    form_ocr.validate_form_ocr_result(post_launch),
                    post_launch,
                )

    def test_process_cleanup_failure_propagates_and_releases_slot(self):
        with self.backend(), patch.object(
            form_ocr, "_run_tool",
            side_effect=form_ocr.FormOcrProcessCleanupUnproved(),
        ):
            with self.assertRaises(form_ocr.FormOcrProcessCleanupUnproved):
                self.execute()
        self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
        form_ocr._SLOT.release()

    def test_run_tool_bounds_environment_resources_scans_diagnostics_and_reaps(self):
        child = FakeChild(returncode=9)

        def failed_process(argv, **kwargs):
            self.assertEqual(argv[0], sys.executable)
            self.assertEqual(argv[1], "-c")
            self.assertIn("RLIMIT_AS", argv[2])
            self.assertIn("RLIMIT_FSIZE", argv[2])
            self.assertIn("RLIMIT_CPU", argv[2])
            self.assertEqual(argv[3], "/usr/bin/tesseract")
            self.assertEqual(argv[4:], ["form.png", "out", "-l", "eng"])
            self.assertNotIn("DATABASE_URL", kwargs["env"])
            self.assertEqual(kwargs["env"]["OMP_THREAD_LIMIT"], "1")
            self.assertEqual(kwargs["env"]["OMP_NUM_THREADS"], "1")
            self.assertTrue(kwargs["stderr"].writable())
            kwargs["stderr"].write(b"x" * (form_ocr.MAX_DIAGNOSTIC_BYTES + 32))
            return child

        with patch.dict(
            form_ocr.os.environ, {"DATABASE_URL": "private-database", "PATH": "/usr/bin"},
        ), patch.object(form_ocr.subprocess, "Popen", side_effect=failed_process):
            with self.assertRaises(form_ocr.FormOcrToolFailure) as raised:
                form_ocr._run_tool(
                    "/usr/bin/tesseract",
                    ["form.png", "out", "-l", "eng"],
                    4,
                )
        failure = raised.exception
        self.assertEqual(failure.returncode, 9)
        self.assertEqual(failure.diagnostic_bytes, form_ocr.MAX_DIAGNOSTIC_BYTES)
        self.assertTrue(failure.diagnostics_truncated)
        self.assertTrue(child.reaped)

    def test_run_tool_timeout_cancellation_and_unproved_reap(self):
        child = FakeChild(hang=True)
        with patch.object(form_ocr.subprocess, "Popen", return_value=child), patch.object(
            form_ocr.time, "monotonic", side_effect=[0, 0, 10],
        ), patch.object(form_ocr.time, "sleep"):
            with self.assertRaises(subprocess.TimeoutExpired):
                form_ocr._run_tool("/fake/tesseract", [], 5)
        self.assertTrue(child.killed)
        self.assertTrue(child.reaped)

        cancelled_child = FakeChild(hang=True)
        calls = []

        def check():
            calls.append(True)
            if len(calls) == 2:
                raise OperationCancelled("synthetic cancellation")

        with patch.object(
            form_ocr.subprocess, "Popen", return_value=cancelled_child,
        ), patch.object(form_ocr.time, "sleep"):
            with self.assertRaises(OperationCancelled):
                form_ocr._run_tool("/fake/tesseract", [], 5, check)
        self.assertTrue(cancelled_child.killed)
        self.assertTrue(cancelled_child.reaped)

        forbidden = MockSideEffect(AssertionError("cancelled before launch"))
        with patch.object(form_ocr.subprocess, "Popen", side_effect=forbidden):
            with self.assertRaises(OperationCancelled):
                form_ocr._run_tool(
                    "/fake/tesseract", [], 5,
                    lambda: (_ for _ in ()).throw(OperationCancelled("early")),
                )

        unreapable = UnreapableChild()
        with patch.object(
            form_ocr.subprocess, "Popen", return_value=unreapable,
        ), patch.object(form_ocr.time, "monotonic", side_effect=[0, 10]):
            with self.assertRaises(form_ocr.FormOcrProcessCleanupUnproved) as cleanup:
                form_ocr._run_tool("/fake/tesseract", [], 5)
        self.assertIsInstance(cleanup.exception.__cause__, subprocess.TimeoutExpired)
        self.assertTrue(unreapable.killed)

    def test_result_validator_rejects_malformed_or_contradictory_records(self):
        _, valid = self.successful_result()
        self.assertEqual(form_ocr.validate_form_ocr_result(valid), valid)
        mutations = (
            lambda item: item.update(extra="x"),
            lambda item: item.pop("reason"),
            lambda item: item.update(status="ANALYZED"),
            lambda item: item.update(reason="OCR_UNKNOWN_CODE"),
            lambda item: item.update(invoked=False),
            lambda item: item.update(engine="other"),
            lambda item: item.update(input_sha256="A" * 64),
            lambda item: item.update(image_width=None),
            lambda item: item.update(image_width=True),
            lambda item: item.update(image_width=form_ocr.MAX_IMAGE_DIMENSION,
                                     image_height=form_ocr.MAX_IMAGE_DIMENSION),
            lambda item: item.update(line_count=2),
            lambda item: item.update(word_count=True),
            lambda item: item.update(word_count=10_000),
            lambda item: item.update(confidence_min=101),
            lambda item: item.update(confidence_min=None),
            lambda item: item.update(truncated=1),
            lambda item: item.update(lines=[{"text": "Email", "confidence": 50, "x": 1}]),
            lambda item: item.update(lines=[{"text": "Email\naddress", "confidence": 50}]),
            lambda item: item.update(lines=[{"text": " Email", "confidence": 50}]),
            lambda item: item.update(lines=[{"text": "x" * (form_ocr.MAX_LINE_CHARS + 1),
                                             "confidence": 50}]),
            lambda item: item.update(lines=[{"text": "Email", "confidence": True}]),
            lambda item: item.update(lines=[{"text": "Email", "confidence": 101}]),
            lambda item: item.update(lines=[{"text": "Email", "confidence": 50}] * 81),
            lambda item: item.update(reason="OCR_TEXT_EMPTY"),
            lambda item: item.update(invoked=False, reason="OCR_TEXT_REVIEW_REQUIRED",
                                     engine=None, language=None, page_segmentation=None),
            lambda item: item.update(reason="OCR_BACKEND_UNAVAILABLE", invoked=False,
                                     engine=None, language=None, page_segmentation=None),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                corrupt = copy.deepcopy(valid)
                mutate(corrupt)
                with self.assertRaises(ValueError):
                    form_ocr.validate_form_ocr_result(corrupt)

    def test_result_validator_rejects_precedence_and_invocation_contradictions(self):
        _, success = self.successful_result()
        blocked_structured = self.execute(analysis=STRUCTURED_ANALYSIS)
        blocked_manual = self.execute(dom=None, accessibility=None)
        with patch.object(form_ocr, "RESOURCE_LIMITS_AVAILABLE", True), patch.object(
            form_ocr.shutil, "which", return_value=None,
        ):
            backend_missing = self.execute()
        for record in (success, blocked_structured, blocked_manual, backend_missing):
            self.assertEqual(form_ocr.validate_form_ocr_result(record), record)
        self.assertEqual(
            (blocked_structured["reason"], blocked_structured["source_precedence"]),
            ("OCR_PRECEDENCE_NOT_ELIGIBLE", "SOURCE_DATA_AVAILABLE"),
        )
        self.assertEqual(
            (blocked_manual["reason"], blocked_manual["source_precedence"]),
            ("OCR_PRECEDENCE_NOT_ELIGIBLE", "MANUAL_REVIEW_REQUIRED"),
        )
        self.assertEqual(
            (backend_missing["reason"], backend_missing["source_precedence"]),
            ("OCR_BACKEND_UNAVAILABLE", "OCR_FALLBACK_ELIGIBLE"),
        )

        def with_source(record, source):
            corrupt = copy.deepcopy(record)
            corrupt["source_precedence"] = source
            return corrupt

        for source in ("SOURCE_DATA_AVAILABLE", "MANUAL_REVIEW_REQUIRED"):
            with self.subTest(invoked_with_source=source):
                with self.assertRaises(ValueError):
                    form_ocr.validate_form_ocr_result(with_source(success, source))
        with self.assertRaises(ValueError):
            form_ocr.validate_form_ocr_result(with_source(
                blocked_structured, "OCR_FALLBACK_ELIGIBLE",
            ))
        with self.assertRaises(ValueError):
            form_ocr.validate_form_ocr_result(with_source(
                blocked_manual, "OCR_FALLBACK_ELIGIBLE",
            ))
        for source in ("MANUAL_REVIEW_REQUIRED", "SOURCE_DATA_AVAILABLE"):
            with self.subTest(backend_with_source=source):
                with self.assertRaises(ValueError):
                    form_ocr.validate_form_ocr_result(with_source(
                        backend_missing, source,
                    ))
        with self.assertRaises(ValueError):
            form_ocr.validate_form_ocr_result(with_source(
                success, "OCR_FALLBACK_ELIGIBLE",
            ) | {
                "reason": "OCR_PRECEDENCE_NOT_ELIGIBLE",
                "invoked": False,
                "engine": None,
                "language": None,
                "page_segmentation": None,
                "lines": [],
                "line_count": 0,
                "word_count": 0,
                "confidence_min": None,
                "confidence_mean": None,
            })

    @unittest.skipUnless(
        form_ocr.local_form_ocr_capability(),
        "Local Tesseract is only available in the supported Linux image",
    )
    def test_real_local_tesseract_recognizes_synthetic_form_and_stays_review_only(self):
        image = custom_rendered_form()
        started = time.monotonic()
        result = self.execute(image, capability=form_ocr.local_form_ocr_capability())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, form_ocr.TOTAL_TIMEOUT + 5)
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_TEXT_REVIEW_REQUIRED")
        self.assertTrue(result["invoked"])
        self.assertEqual(result["engine"], "tesseract")
        self.assertEqual(result["language"], "eng")
        self.assertEqual(result["page_segmentation"], 6)
        self.assertEqual(result["input_sha256"], hashlib.sha256(image).hexdigest())
        self.assertEqual((result["image_width"], result["image_height"]), (1200, 720))
        text = " ".join(line["text"] for line in result["lines"]).casefold()
        for label in ("application form", "email address", "full name", "portfolio link"):
            self.assertIn(label, text)
        self.assertGreaterEqual(result["confidence_min"], form_ocr.OCR_MIN_CONFIDENCE)
        self.assertGreaterEqual(result["word_count"], 8)
        self.assertFalse(result["truncated"])
        self.assertFalse(result["redacted"])
        self.assertEqual(form_ocr.validate_form_ocr_result(result), result)
        serialized = json.dumps(result)
        self.assertNotIn("mjobs-form-ocr-", serialized)
        self.assertTrue(form_ocr._SLOT.acquire(blocking=False))
        form_ocr._SLOT.release()

    @unittest.skipUnless(
        form_ocr.local_form_ocr_capability(),
        "Local Tesseract is only available in the supported Linux image",
    )
    def test_real_local_tesseract_blank_image_reports_empty_text_for_review(self):
        result = self.execute(
            _png(600, 400), capability=form_ocr.local_form_ocr_capability(),
        )
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_TEXT_EMPTY")
        self.assertTrue(result["invoked"])
        self.assertEqual(result["lines"], [])
        self.assertIsNone(result["confidence_min"])
        self.assertEqual(form_ocr.validate_form_ocr_result(result), result)


class MockSideEffect:
    """Patch side effect that fails the test if called."""

    def __init__(self, error):
        self.error = error

    def __call__(self, *args, **kwargs):
        raise self.error


if __name__ == "__main__":
    unittest.main()
