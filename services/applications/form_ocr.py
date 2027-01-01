"""Bounded local Tesseract fallback for custom-rendered application forms.

Execution is gated by the pure source-precedence rules from
``services.applications.form_source_precedence``: OCR is attempted only for an
``OCR_FALLBACK_ELIGIBLE`` observation where the DOM, accessibility tree, and
provider metadata are all explicitly ``ABSENT`` and the server attests a
literal-true local OCR capability.

This module never fetches a page, interacts with controls, submits, or changes
a profile or application. It runs only the local ``tesseract`` binary already
present in the supported Linux MJobs image, with bounded input, output, time,
resource limits, and sanitized diagnostics. Every outcome is review-only and
never authorizes submission. Recognized text is capped and obvious private
value patterns are redacted before the result is persisted or returned.
"""
from __future__ import annotations

from io import BytesIO
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

from PIL import Image, UnidentifiedImageError

from packages.domain.filesystem_bounds import (
    FilesystemOperationTimeout,
    bounded_filesystem_call,
    bounded_filesystem_cleanup,
)
from services.applications.controlled_dry_run import ControlledDryRunError
from services.applications.form_source_precedence import (
    MANUAL_REVIEW_REQUIRED,
    OCR_FALLBACK_ELIGIBLE,
    SOURCE_DATA_AVAILABLE,
    derive_form_source_precedence,
)
from workers.operations import (
    OperationCancelled,
    OperationControlUnavailable,
    OperationTimedOut,
)


ENGINE = "tesseract"
LANGUAGE = "eng"
PAGE_SEGMENTATION_MODE = 6
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_DIMENSION = 2400
MAX_IMAGE_PIXELS = 4_000_000
MAX_OUTPUT_BYTES = 1024 * 1024
MAX_LINES = 80
MAX_LINE_CHARS = 240
MAX_WORDS = 1000
OCR_MIN_CONFIDENCE = 70
PROCESS_TIMEOUT = 10
TOTAL_TIMEOUT = 20
STORAGE_TIMEOUT_SECONDS = 2.0
MAX_DIAGNOSTIC_BYTES = 16 * 1024
PROCESS_CLEANUP_TIMEOUT = 2
RESOURCE_LIMITS_AVAILABLE = sys.platform.startswith("linux")
_SLOT = threading.BoundedSemaphore(1)
# Exec replaces the helper process, so subprocess timeout kills the actual tool.
# Do not use preexec_fn in the threaded API process.
_LIMIT_AND_EXEC = (
    "import os,resource,sys; "
    "resource.setrlimit(resource.RLIMIT_AS,(805306368,805306368)); "
    "resource.setrlimit(resource.RLIMIT_FSIZE,(16777216,16777216)); "
    "resource.setrlimit(resource.RLIMIT_CPU,(12,12)); "
    "resource.setrlimit(resource.RLIMIT_CORE,(0,0)); "
    "os.execv(sys.argv[1],sys.argv[1:])"
)

STATUS_REVIEW_REQUIRED = "REVIEW_REQUIRED"
REASON_PRECEDENCE_NOT_ELIGIBLE = "OCR_PRECEDENCE_NOT_ELIGIBLE"
REASON_BACKEND_UNAVAILABLE = "OCR_BACKEND_UNAVAILABLE"
REASON_BUSY = "OCR_BUSY"
REASON_IMAGE_INVALID = "OCR_IMAGE_INVALID"
REASON_IMAGE_TOO_LARGE = "OCR_IMAGE_TOO_LARGE"
REASON_TOOL_TIMEOUT = "OCR_TOOL_TIMEOUT"
REASON_TOOL_LAUNCH_FAILED = "OCR_TOOL_LAUNCH_FAILED"
REASON_TOOL_FAILED = "OCR_TOOL_FAILED"
REASON_OUTPUT_MISSING = "OCR_OUTPUT_MISSING"
REASON_OUTPUT_INVALID = "OCR_OUTPUT_INVALID"
REASON_TEXT_EMPTY = "OCR_TEXT_EMPTY"
REASON_TEXT_UNCERTAIN = "OCR_TEXT_UNCERTAIN"
REASON_TEXT_REVIEW_REQUIRED = "OCR_TEXT_REVIEW_REQUIRED"
REASON_STORAGE_UNAVAILABLE = "OCR_STORAGE_UNAVAILABLE"
REASON_STORAGE_TIMEOUT = "OCR_STORAGE_TIMEOUT"

_NEVER_INVOKED_REASONS = frozenset({
    REASON_PRECEDENCE_NOT_ELIGIBLE,
    REASON_BACKEND_UNAVAILABLE,
    REASON_BUSY,
    REASON_IMAGE_INVALID,
    REASON_IMAGE_TOO_LARGE,
})
_TEXT_REASONS = frozenset({
    REASON_TEXT_REVIEW_REQUIRED,
    REASON_TEXT_UNCERTAIN,
})
_INVOKED_ONLY_REASONS = _TEXT_REASONS | frozenset({
    REASON_TOOL_TIMEOUT,
    REASON_TOOL_LAUNCH_FAILED,
    REASON_TOOL_FAILED,
    REASON_OUTPUT_MISSING,
    REASON_OUTPUT_INVALID,
    REASON_TEXT_EMPTY,
})
_FLEXIBLE_INVOCATION_REASONS = frozenset({
    REASON_STORAGE_UNAVAILABLE,
    REASON_STORAGE_TIMEOUT,
})
_ALLOWED_REASONS = (
    _NEVER_INVOKED_REASONS | _INVOKED_ONLY_REASONS | _FLEXIBLE_INVOCATION_REASONS
)
_ALLOWED_PRECEDENCE = frozenset({
    MANUAL_REVIEW_REQUIRED,
    OCR_FALLBACK_ELIGIBLE,
    SOURCE_DATA_AVAILABLE,
})
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_RESULT_KEYS = {
    "status",
    "reason",
    "invoked",
    "source_precedence",
    "engine",
    "language",
    "page_segmentation",
    "input_sha256",
    "image_width",
    "image_height",
    "line_count",
    "word_count",
    "confidence_min",
    "confidence_mean",
    "truncated",
    "redacted",
    "lines",
}
_LINE_KEYS = {"text", "confidence"}
_TSV_HEADER = (
    "level", "page_num", "block_num", "par_num", "line_num", "word_num",
    "left", "top", "width", "height", "conf", "text",
)
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LINE_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_PRIVATE_PATTERNS = (
    re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE),
    re.compile(
        r"\b(?:bearer\s+)?(?:gh[pousr]_[A-Z0-9_]{12,}|sk-[A-Z0-9_-]{12,}|"
        r"xox[baprs]-[A-Z0-9-]{12,})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\beyJ[A-Z0-9_-]{5,}\.[A-Z0-9_-]{5,}\.[A-Z0-9_-]{5,}\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:password|passwd|token|api[_ -]?key|access[_ -]?token|"
        r"auth[_ -]?token|client[_ -]?secret|cookie)\s*[:=]\s*[^\s,;]+",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<!\w)(?:\+?1[ .-]?)?(?:\(?\d{3}\)?[ .-]?)\d{3}[ .-]?\d{4}(?!\w)"
    ),
)


class FormOcrToolFailure(subprocess.SubprocessError):
    """Sanitized nonzero child result with metadata, never diagnostic contents."""

    def __init__(self, returncode, diagnostic_bytes, diagnostics_truncated):
        self.returncode = returncode
        self.diagnostic_bytes = diagnostic_bytes
        self.diagnostics_truncated = diagnostics_truncated
        super().__init__(f"OCR tool exited with status {returncode}")


class FormOcrProcessCleanupUnproved(Exception):
    """An owned local OCR child could not be proven reaped."""

    MESSAGE = "Form OCR process cleanup could not be proven"

    def __init__(self):
        super().__init__(self.MESSAGE)


class FormOcrImageError(Exception):
    """Fixed image-validation reason, without image bytes or parser details."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def local_form_ocr_capability():
    """Return a literal server-side capability attestation for this runtime.

    True only on the supported Linux runtime with the bundled local Tesseract
    executable available. No host package installation or remote OCR service is
    consulted.
    """
    return bool(RESOURCE_LIMITS_AVAILABLE and shutil.which(ENGINE) is not None)


def _reap_owned_process(process, cause=None):
    if process.poll() is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        except PermissionError:
            raise FormOcrProcessCleanupUnproved() from cause
    try:
        process.wait(timeout=PROCESS_CLEANUP_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise FormOcrProcessCleanupUnproved() from cause


def _run_tool(executable, args, timeout, check=None):
    """Run one local OCR tool with bounded time, resources, and diagnostics."""
    if check is not None:
        check()
    argv = [sys.executable, "-c", _LIMIT_AND_EXEC, executable, *args]
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryFile(mode="w+b") as diagnostics:
        env = {key: os.environ[key]
               for key in ("PATH", "LANG", "LC_ALL", "TMPDIR")
               if key in os.environ}
        env.update({"OMP_THREAD_LIMIT": "1", "OMP_NUM_THREADS": "1"})
        process = subprocess.Popen(
            argv, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=diagnostics, env=env,
        )
        pending = None
        try:
            while process.poll() is None:
                if check is not None:
                    check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                time.sleep(min(0.05, remaining))
            returncode = process.wait()
        except BaseException as error:
            pending = error
            raise
        finally:
            _reap_owned_process(process, pending)
        diagnostics.flush()
        diagnostics.seek(0, os.SEEK_END)
        diagnostic_size = diagnostics.tell()
    if returncode != 0:
        raise FormOcrToolFailure(
            returncode,
            min(diagnostic_size, MAX_DIAGNOSTIC_BYTES),
            diagnostic_size > MAX_DIAGNOSTIC_BYTES,
        )


def _cleanup_directory(directory):
    try:
        directory.cleanup()
    except Exception:
        pass


def _image_digest(image):
    if type(image) is not bytes:
        return None
    return hashlib.sha256(image).hexdigest()


def _normalized_form_image(image):
    if type(image) is not bytes or not image:
        raise FormOcrImageError(REASON_IMAGE_INVALID)
    if len(image) > MAX_IMAGE_BYTES:
        raise FormOcrImageError(REASON_IMAGE_TOO_LARGE)
    try:
        with Image.open(BytesIO(image)) as source:
            if source.format not in ("PNG", "JPEG"):
                raise FormOcrImageError(REASON_IMAGE_INVALID)
            if getattr(source, "n_frames", 1) != 1:
                raise FormOcrImageError(REASON_IMAGE_INVALID)
            width, height = source.size
            if (type(width) is not int or type(height) is not int
                    or width < 1 or height < 1
                    or width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION
                    or width * height > MAX_IMAGE_PIXELS):
                raise FormOcrImageError(REASON_IMAGE_INVALID)
            source.load()
            normalized = source.convert("RGB")
            output = BytesIO()
            normalized.save(output, format="PNG")
            return output.getvalue(), width, height
    except FormOcrImageError:
        raise
    except (UnidentifiedImageError, OSError, ValueError,
            Image.DecompressionBombError):
        raise FormOcrImageError(REASON_IMAGE_INVALID) from None


def _sanitize_text(value):
    # Replace control characters before whitespace collapsing so a word with
    # a leading or trailing control character cannot leave padded line text.
    text = " ".join(_CONTROL_CHARS.sub(" ", str(value)).split())
    redacted = False
    for pattern in _PRIVATE_PATTERNS:
        text, count = pattern.subn("[REDACTED]", text)
        redacted = redacted or count > 0
    truncated = False
    if len(text) > MAX_LINE_CHARS:
        text = text[:MAX_LINE_CHARS].rstrip()
        truncated = True
    return text.strip(), redacted, truncated


def _parse_tsv(content):
    """Return (lines, truncated, invalid) from bounded Tesseract TSV output."""
    text = content.decode("utf-8", errors="replace")
    rows = text.splitlines()
    if not rows or tuple(rows[0].split("\t")) != _TSV_HEADER:
        return [], 0, [], False, False, True
    grouped = {}
    order = []
    truncated = False
    parsed_words = 0
    for raw in rows[1:]:
        if parsed_words >= MAX_WORDS:
            truncated = True
            break
        cols = raw.split("\t", 11)
        if len(cols) != 12 or cols[0] != "5":
            continue
        try:
            confidence = float(cols[10])
        except ValueError:
            continue
        if not math.isfinite(confidence) or confidence < 0:
            continue
        word = " ".join(cols[11].split())
        if not word:
            continue
        key = (cols[1], cols[2], cols[3], cols[4])
        if key not in grouped:
            if len(grouped) >= MAX_LINES:
                truncated = True
                break
            grouped[key] = []
            order.append(key)
        words = grouped[key]
        if len(words) >= MAX_WORDS:
            truncated = True
            continue
        word_confidence = max(0, min(100, int(round(confidence))))
        words.append((word, word_confidence))
        parsed_words += 1
    lines = []
    kept_words = 0
    kept_confs = []
    redacted_any = False
    for key in order:
        words = grouped[key]
        if not words:
            continue
        clean, was_redacted, was_cut = _sanitize_text(
            " ".join(word for word, _ in words)
        )
        truncated = truncated or was_cut
        redacted_any = redacted_any or was_redacted
        if not clean:
            continue
        confidences = [confidence for _, confidence in words]
        lines.append({
            "text": clean,
            "confidence": min(confidences),
        })
        kept_words += len(confidences)
        kept_confs.extend(confidences)
    return lines, kept_words, kept_confs, truncated, redacted_any, False


def _result(
    *,
    reason,
    source_precedence,
    invoked=False,
    input_sha256=None,
    image_width=None,
    image_height=None,
    lines=None,
    word_count=0,
    confidence_min=None,
    confidence_mean=None,
    truncated=False,
    redacted=False,
):
    safe_lines = [
        {"text": line["text"], "confidence": line["confidence"]}
        for line in (lines or [])
    ]
    return {
        "status": STATUS_REVIEW_REQUIRED,
        "reason": reason,
        "invoked": bool(invoked),
        "source_precedence": source_precedence,
        "engine": ENGINE if invoked else None,
        "language": LANGUAGE if invoked else None,
        "page_segmentation": PAGE_SEGMENTATION_MODE if invoked else None,
        "input_sha256": input_sha256,
        "image_width": image_width,
        "image_height": image_height,
        "line_count": len(safe_lines),
        "word_count": word_count,
        "confidence_min": confidence_min,
        "confidence_mean": confidence_mean,
        "truncated": bool(truncated),
        "redacted": bool(redacted),
        "lines": safe_lines,
    }


def _failure(
    reason,
    *,
    source_precedence,
    invoked,
    digest,
    width,
    height,
):
    return _result(
        reason=reason,
        source_precedence=source_precedence,
        invoked=invoked,
        input_sha256=digest,
        image_width=width,
        image_height=height,
    )


def _execute_form_ocr(
    image,
    *,
    analysis,
    provider_id,
    form_id,
    observation_id,
    dom_available=None,
    accessibility_available=None,
    trusted_server_ocr_capability=None,
    check=None,
):
    """Run bounded local OCR only for an OCR-fallback-eligible observation.

    All outcomes return a fixed, value-free review record. Process cleanup
    failure and caller cancellation control exceptions propagate instead of
    being recorded as a review outcome.
    """
    source_precedence = derive_form_source_precedence(
        analysis,
        provider_id=provider_id,
        form_id=form_id,
        observation_id=observation_id,
        dom_available=dom_available,
        accessibility_available=accessibility_available,
        trusted_server_ocr_capability=trusted_server_ocr_capability,
    )
    digest = _image_digest(image)
    if source_precedence != OCR_FALLBACK_ELIGIBLE:
        return _result(
            reason=REASON_PRECEDENCE_NOT_ELIGIBLE,
            source_precedence=source_precedence,
            input_sha256=digest,
        )
    if check is not None:
        check()
    engine = shutil.which(ENGINE) if RESOURCE_LIMITS_AVAILABLE else None
    if not RESOURCE_LIMITS_AVAILABLE or engine is None:
        return _result(
            reason=REASON_BACKEND_UNAVAILABLE,
            source_precedence=source_precedence,
            input_sha256=digest,
        )
    try:
        png, width, height = _normalized_form_image(image)
    except FormOcrImageError as error:
        return _result(
            reason=error.code,
            source_precedence=source_precedence,
            input_sha256=digest,
        )
    if check is not None:
        check()
    if not _SLOT.acquire(blocking=False):
        return _result(
            reason=REASON_BUSY,
            source_precedence=source_precedence,
            input_sha256=digest,
            image_width=width,
            image_height=height,
        )
    try:
        launch_attempted = False
        directory = None
        try:
            deadline = time.monotonic() + TOTAL_TIMEOUT
            directory = bounded_filesystem_call(
                lambda: tempfile.TemporaryDirectory(prefix="mjobs-form-ocr-"),
                timeout=STORAGE_TIMEOUT_SECONDS,
                timeout_code=REASON_STORAGE_TIMEOUT,
            )
            root = Path(directory.name)
            source = root / "form.png"
            output = root / "form"
            bounded_filesystem_call(
                lambda: source.write_bytes(png),
                timeout=STORAGE_TIMEOUT_SECONDS,
                timeout_code=REASON_STORAGE_TIMEOUT,
            )
            engine = shutil.which(ENGINE)
            if engine is None:
                return _result(
                    reason=REASON_BACKEND_UNAVAILABLE,
                    source_precedence=source_precedence,
                    input_sha256=digest,
                    image_width=width,
                    image_height=height,
                )
            timeout = max(0.01, min(PROCESS_TIMEOUT, deadline - time.monotonic()))
            args = [
                str(source), str(output),
                "-l", LANGUAGE,
                "--psm", str(PAGE_SEGMENTATION_MODE),
                "tsv",
            ]
            launch_attempted = True
            if check is None:
                _run_tool(engine, args, timeout)
            else:
                _run_tool(engine, args, timeout, check)
            if check is not None:
                check()
            output_path = output.with_suffix(".tsv")

            def read_output():
                if not output_path.is_file():
                    return None
                with output_path.open("rb") as stream:
                    return stream.read(MAX_OUTPUT_BYTES + 1)

            content = bounded_filesystem_call(
                read_output,
                timeout=STORAGE_TIMEOUT_SECONDS,
                timeout_code=REASON_STORAGE_TIMEOUT,
            )
            if content is None:
                return _failure(
                    REASON_OUTPUT_MISSING,
                    source_precedence=source_precedence,
                    invoked=True,
                    digest=digest,
                    width=width,
                    height=height,
                )
            output_truncated = len(content) > MAX_OUTPUT_BYTES
            content = content[:MAX_OUTPUT_BYTES]
            lines, word_count, confidences, truncated, redacted, invalid = _parse_tsv(content)
            if invalid:
                return _failure(
                    REASON_OUTPUT_INVALID,
                    source_precedence=source_precedence,
                    invoked=True,
                    digest=digest,
                    width=width,
                    height=height,
                )
            truncated = truncated or output_truncated
            if not lines:
                return _result(
                    reason=REASON_TEXT_EMPTY,
                    source_precedence=source_precedence,
                    invoked=True,
                    input_sha256=digest,
                    image_width=width,
                    image_height=height,
                    truncated=truncated,
                    redacted=redacted,
                )
            confidence_min = min(confidences)
            confidence_mean = int(round(sum(confidences) / len(confidences)))
            uncertain = truncated or confidence_min < OCR_MIN_CONFIDENCE
            return _result(
                reason=(REASON_TEXT_UNCERTAIN if uncertain
                        else REASON_TEXT_REVIEW_REQUIRED),
                source_precedence=source_precedence,
                invoked=True,
                input_sha256=digest,
                image_width=width,
                image_height=height,
                lines=lines,
                word_count=word_count,
                confidence_min=confidence_min,
                confidence_mean=confidence_mean,
                truncated=truncated,
                redacted=redacted,
            )
        except (OperationCancelled, OperationControlUnavailable,
                OperationTimedOut, ControlledDryRunError):
            raise
        except FormOcrProcessCleanupUnproved:
            raise
        except subprocess.TimeoutExpired:
            return _failure(
                REASON_TOOL_TIMEOUT,
                source_precedence=source_precedence,
                invoked=True,
                digest=digest,
                width=width,
                height=height,
            )
        except FileNotFoundError:
            if not launch_attempted:
                return _failure(
                    REASON_STORAGE_UNAVAILABLE,
                    source_precedence=source_precedence,
                    invoked=False,
                    digest=digest,
                    width=width,
                    height=height,
                )
            return _failure(
                REASON_TOOL_LAUNCH_FAILED,
                source_precedence=source_precedence,
                invoked=True,
                digest=digest,
                width=width,
                height=height,
            )
        except FormOcrToolFailure:
            return _failure(
                REASON_TOOL_FAILED,
                source_precedence=source_precedence,
                invoked=True,
                digest=digest,
                width=width,
                height=height,
            )
        except FilesystemOperationTimeout:
            return _failure(
                REASON_STORAGE_TIMEOUT,
                source_precedence=source_precedence,
                invoked=launch_attempted,
                digest=digest,
                width=width,
                height=height,
            )
        except OSError:
            return _failure(
                REASON_STORAGE_UNAVAILABLE,
                source_precedence=source_precedence,
                invoked=launch_attempted,
                digest=digest,
                width=width,
                height=height,
            )
        except subprocess.SubprocessError:
            return _failure(
                REASON_TOOL_FAILED,
                source_precedence=source_precedence,
                invoked=True,
                digest=digest,
                width=width,
                height=height,
            )
        except ValueError:
            return _failure(
                REASON_OUTPUT_INVALID,
                source_precedence=source_precedence,
                invoked=True,
                digest=digest,
                width=width,
                height=height,
            )
        finally:
            if directory is not None:
                bounded_filesystem_cleanup(
                    lambda: _cleanup_directory(directory),
                )
    finally:
        _SLOT.release()


def execute_form_ocr(
    image,
    *,
    analysis,
    provider_id,
    form_id,
    observation_id,
    dom_available=None,
    accessibility_available=None,
    trusted_server_ocr_capability=None,
    check=None,
):
    """Execute bounded local OCR and validate the review record before return.

    Process cleanup failure and caller cancellation, timeout, and pause-gate
    control exceptions propagate instead of becoming review outcomes.
    """
    return validate_form_ocr_result(_execute_form_ocr(
        image,
        analysis=analysis,
        provider_id=provider_id,
        form_id=form_id,
        observation_id=observation_id,
        dom_available=dom_available,
        accessibility_available=accessibility_available,
        trusted_server_ocr_capability=trusted_server_ocr_capability,
        check=check,
    ))


def recognize_source_image(image, *, source_id, page_url, card_index, check=None):
    """Recognize one image-backed source description after DOM sources fail.

    This uses the same bounded local Tesseract runtime as application-form OCR,
    but records a source-specific observation identity. The caller must only
    invoke it for one image explicitly placed in a labelled description field
    after the structured and accessibility extractors found no usable text.
    """
    if (not isinstance(source_id, str) or not source_id.strip()
            or not isinstance(page_url, str) or not page_url.strip()
            or type(card_index) is not int or card_index < 0):
        return _result(
            reason=REASON_PRECEDENCE_NOT_ELIGIBLE,
            source_precedence=MANUAL_REVIEW_REQUIRED,
        )
    observation_id = hashlib.sha256(
        f"{source_id}\0{page_url}\0{card_index}".encode("utf-8")
    ).hexdigest()
    capability = local_form_ocr_capability()
    return execute_form_ocr(
        image,
        analysis={"status": "ANALYZED", "reason": None, "fields": []},
        provider_id="company_source",
        form_id=source_id,
        observation_id=observation_id,
        dom_available="ABSENT",
        accessibility_available="ABSENT",
        trusted_server_ocr_capability=capability,
        check=check,
    )


def validate_form_ocr_result(value):
    """Validate and copy one bounded, review-only OCR result.

    Raises ``ValueError`` for malformed, contradictory, or out-of-range data so
    durable replay fails closed instead of trusting a corrupt receipt.
    """
    if type(value) is not dict or set(value) != _RESULT_KEYS:
        raise ValueError("invalid OCR result shape")
    if value["status"] != STATUS_REVIEW_REQUIRED:
        raise ValueError("invalid OCR status")
    reason = value["reason"]
    if type(reason) is not str or reason not in _ALLOWED_REASONS:
        raise ValueError("invalid OCR reason")
    invoked = value["invoked"]
    if type(invoked) is not bool:
        raise ValueError("invalid OCR invocation flag")
    if (reason in _NEVER_INVOKED_REASONS and invoked) or (
            reason in _INVOKED_ONLY_REASONS and not invoked):
        raise ValueError("contradictory OCR invocation flag")
    source_precedence = value["source_precedence"]
    if (type(source_precedence) is not str
            or source_precedence not in _ALLOWED_PRECEDENCE):
        raise ValueError("invalid OCR source precedence")
    if reason == REASON_PRECEDENCE_NOT_ELIGIBLE:
        if source_precedence == OCR_FALLBACK_ELIGIBLE:
            raise ValueError("contradictory OCR source precedence")
    elif source_precedence != OCR_FALLBACK_ELIGIBLE:
        raise ValueError("contradictory OCR source precedence")
    engine = value["engine"]
    language = value["language"]
    segmentation = value["page_segmentation"]
    if invoked:
        if (engine != ENGINE or language != LANGUAGE
                or type(segmentation) is not int
                or segmentation != PAGE_SEGMENTATION_MODE):
            raise ValueError("invalid OCR engine provenance")
    elif engine is not None or language is not None or segmentation is not None:
        raise ValueError("OCR provenance present without invocation")
    digest = value["input_sha256"]
    if digest is not None and (type(digest) is not str or not _SHA256.fullmatch(digest)):
        raise ValueError("invalid OCR input digest")
    if invoked and digest is None:
        raise ValueError("missing OCR input digest")
    width, height = value["image_width"], value["image_height"]
    if (width is None) != (height is None):
        raise ValueError("incomplete OCR image dimensions")
    if width is not None:
        if (type(width) is not int or type(height) is not int
                or not 1 <= width <= MAX_IMAGE_DIMENSION
                or not 1 <= height <= MAX_IMAGE_DIMENSION
                or width * height > MAX_IMAGE_PIXELS):
            raise ValueError("invalid OCR image dimensions")
        if digest is None:
            raise ValueError("OCR image dimensions without input digest")
    if invoked and width is None:
        raise ValueError("missing OCR image dimensions")
    if (reason in {REASON_PRECEDENCE_NOT_ELIGIBLE, REASON_IMAGE_INVALID,
                   REASON_IMAGE_TOO_LARGE}
            and width is not None):
        raise ValueError("OCR image dimensions contradict reason")
    lines = value["lines"]
    if type(lines) is not list or len(lines) > MAX_LINES:
        raise ValueError("invalid OCR line list")
    safe_lines = []
    for line in lines:
        if type(line) is not dict or set(line) != _LINE_KEYS:
            raise ValueError("invalid OCR line shape")
        text = line["text"]
        confidence = line["confidence"]
        if (type(text) is not str or not text or text.strip() != text
                or len(text) > MAX_LINE_CHARS or _LINE_CONTROL.search(text)):
            raise ValueError("invalid OCR line text")
        if (type(confidence) is not int or isinstance(confidence, bool)
                or not 0 <= confidence <= 100):
            raise ValueError("invalid OCR line confidence")
        safe_lines.append({"text": text, "confidence": confidence})
    line_count = value["line_count"]
    if (type(line_count) is not int or line_count != len(safe_lines)):
        raise ValueError("invalid OCR line count")
    if safe_lines and reason not in _TEXT_REASONS:
        raise ValueError("OCR lines contradict reason")
    if not safe_lines and reason in _TEXT_REASONS:
        raise ValueError("OCR text reason without lines")
    for key in ("truncated", "redacted"):
        if type(value[key]) is not bool:
            raise ValueError("invalid OCR flag")
    truncated = value["truncated"]
    redacted = value["redacted"]
    if not invoked and (truncated or redacted):
        raise ValueError("OCR text flags present without invocation")
    if invoked and reason not in _TEXT_REASONS:
        if redacted:
            raise ValueError("OCR redaction flag contradicts non-text outcome")
        if truncated and reason != REASON_TEXT_EMPTY:
            raise ValueError("OCR truncation flag contradicts failure outcome")
    word_count = value["word_count"]
    if (type(word_count) is not int or isinstance(word_count, bool)
            or not 0 <= word_count <= MAX_WORDS):
        raise ValueError("invalid OCR word count")
    if word_count and not safe_lines:
        raise ValueError("OCR word count without lines")
    if word_count < len(safe_lines):
        raise ValueError("OCR word count below line count")
    confidence_min = value["confidence_min"]
    confidence_mean = value["confidence_mean"]
    if safe_lines:
        for confidence in (confidence_min, confidence_mean):
            if (type(confidence) is not int or isinstance(confidence, bool)
                    or not 0 <= confidence <= 100):
                raise ValueError("invalid OCR confidence")
        if confidence_min != min(line["confidence"] for line in safe_lines):
            raise ValueError("OCR minimum confidence contradicts lines")
        if confidence_mean < confidence_min:
            raise ValueError("OCR mean confidence below minimum")
        if (reason == REASON_TEXT_REVIEW_REQUIRED
                and (truncated
                     or confidence_min < OCR_MIN_CONFIDENCE)):
            raise ValueError("OCR review reason contradicts uncertainty")
        if (reason == REASON_TEXT_UNCERTAIN
                and not truncated
                and confidence_min >= OCR_MIN_CONFIDENCE):
            raise ValueError("OCR uncertain reason contradicts confidence")
        if not redacted:
            for line in safe_lines:
                if any(pattern.search(line["text"]) for pattern in _PRIVATE_PATTERNS):
                    raise ValueError("OCR private text without redaction flag")
    elif confidence_min is not None or confidence_mean is not None:
        raise ValueError("OCR confidence without lines")
    return {
        **value,
        "lines": safe_lines,
    }
