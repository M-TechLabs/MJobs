"""Fail-closed synthetic OCR receipt metadata validation (Refs #132)."""
import copy
import hashlib

import pytest

from services.applications import form_ocr


SOURCE_PRECEDENCE = "OCR_FALLBACK_ELIGIBLE"
DIGEST = hashlib.sha256(b"synthetic-ocr-image-132").hexdigest()


def _text_receipt():
    record = form_ocr._result(
        reason="OCR_TEXT_REVIEW_REQUIRED",
        source_precedence=SOURCE_PRECEDENCE,
        invoked=True,
        input_sha256=DIGEST,
        image_width=320,
        image_height=180,
        lines=[
            {"text": "Email address", "confidence": 88},
            {"text": "Full name", "confidence": 91},
        ],
        word_count=4,
        confidence_min=88,
        confidence_mean=90,
        truncated=False,
        redacted=False,
    )
    assert form_ocr.validate_form_ocr_result(record) == record
    return record


def _failure_receipt():
    record = form_ocr._result(
        reason="OCR_TOOL_FAILED",
        source_precedence=SOURCE_PRECEDENCE,
        invoked=True,
        input_sha256=DIGEST,
        image_width=320,
        image_height=180,
    )
    assert form_ocr.validate_form_ocr_result(record) == record
    return record


def test_validator_accepts_consistent_synthetic_text_and_failure_receipts():
    _text_receipt()
    _failure_receipt()
    uncertain = form_ocr._result(
        reason="OCR_TEXT_UNCERTAIN",
        source_precedence=SOURCE_PRECEDENCE,
        invoked=True,
        input_sha256=DIGEST,
        image_width=320,
        image_height=180,
        lines=[{"text": "Synthetic uncertain", "confidence": 45}],
        word_count=1,
        confidence_min=45,
        confidence_mean=45,
        truncated=False,
        redacted=False,
    )
    assert form_ocr.validate_form_ocr_result(uncertain) == uncertain


@pytest.mark.parametrize(
    ("name", "mutate"),
    (
        (
            "invoked_without_digest",
            lambda record: record.update(input_sha256=None),
        ),
        (
            "invoked_without_dimensions",
            lambda record: record.update(image_width=None, image_height=None),
        ),
        (
            "word_count_below_line_count",
            lambda record: record.update(word_count=1),
        ),
        (
            "minimum_confidence_disagrees_with_lines",
            lambda record: record.update(confidence_min=87),
        ),
        (
            "mean_confidence_below_minimum",
            lambda record: record.update(confidence_mean=87),
        ),
        (
            "review_reason_but_uncertain_metadata",
            lambda record: record.update(
                lines=[{"text": "Synthetic low", "confidence": 45}],
                line_count=1,
                word_count=1,
                confidence_min=45,
                confidence_mean=45,
            ),
        ),
        (
            "review_reason_but_truncated",
            lambda record: record.update(truncated=True),
        ),
        (
            "uncertain_reason_but_high_confidence",
            lambda record: record.update(reason="OCR_TEXT_UNCERTAIN"),
        ),
    ),
)
def test_validator_rejects_contradictory_synthetic_text_receipts(name, mutate):
    corrupt = copy.deepcopy(_text_receipt())
    mutate(corrupt)
    with pytest.raises(ValueError):
        form_ocr.validate_form_ocr_result(corrupt)


def test_validator_rejects_word_count_without_lines_on_failure_receipt():
    corrupt = copy.deepcopy(_failure_receipt())
    corrupt["word_count"] = 1
    with pytest.raises(ValueError):
        form_ocr.validate_form_ocr_result(corrupt)


def _backend_unavailable_receipt():
    record = form_ocr._result(
        reason="OCR_BACKEND_UNAVAILABLE",
        source_precedence=SOURCE_PRECEDENCE,
        invoked=False,
        input_sha256=DIGEST,
    )
    assert form_ocr.validate_form_ocr_result(record) == record
    return record


def _empty_text_receipt(*, truncated=False):
    record = form_ocr._result(
        reason="OCR_TEXT_EMPTY",
        source_precedence=SOURCE_PRECEDENCE,
        invoked=True,
        input_sha256=DIGEST,
        image_width=320,
        image_height=180,
        truncated=truncated,
    )
    assert form_ocr.validate_form_ocr_result(record) == record
    return record


@pytest.mark.parametrize(
    ("name", "mutate"),
    (
        (
            "non_invoked_truncated",
            lambda record: record.update(truncated=True),
        ),
        (
            "non_invoked_redacted",
            lambda record: record.update(redacted=True),
        ),
        (
            "non_invoked_dimensions_without_digest",
            lambda record: record.update(
                input_sha256=None, image_width=320, image_height=180,
            ),
        ),
        (
            "precedence_blocked_with_dimensions",
            lambda record: record.update(
                reason="OCR_PRECEDENCE_NOT_ELIGIBLE",
                source_precedence="SOURCE_DATA_AVAILABLE",
                image_width=320,
                image_height=180,
            ),
        ),
    ),
)
def test_validator_rejects_backend_unavailable_provenance_contradictions(name, mutate):
    corrupt = copy.deepcopy(_backend_unavailable_receipt())
    mutate(corrupt)
    with pytest.raises(ValueError):
        form_ocr.validate_form_ocr_result(corrupt)


@pytest.mark.parametrize(
    ("name", "mutate"),
    (
        (
            "tool_failure_truncated",
            lambda record: record.update(truncated=True),
        ),
        (
            "tool_failure_redacted",
            lambda record: record.update(redacted=True),
        ),
        (
            "empty_text_redacted",
            lambda record: record.update(redacted=True),
        ),
    ),
)
def test_validator_rejects_non_text_provenance_flags(name, mutate):
    record = (
        copy.deepcopy(_empty_text_receipt())
        if name == "empty_text_redacted"
        else copy.deepcopy(_failure_receipt())
    )
    mutate(record)
    with pytest.raises(ValueError):
        form_ocr.validate_form_ocr_result(record)


def test_validator_accepts_truncated_empty_text_and_rejects_unredacted_private_text():
    _empty_text_receipt(truncated=True)
    record = copy.deepcopy(_text_receipt())
    record["lines"] = [{"text": "Synthetic applicant@example.invalid", "confidence": 88}]
    record["line_count"] = 1
    record["confidence_min"] = 88
    record["confidence_mean"] = 88
    record["word_count"] = 2
    record["redacted"] = False
    with pytest.raises(ValueError):
        form_ocr.validate_form_ocr_result(record)
