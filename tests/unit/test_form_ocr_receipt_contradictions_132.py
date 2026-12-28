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
