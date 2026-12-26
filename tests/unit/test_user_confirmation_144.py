"""Unit tests for user-reported application confirmation validation (#144)."""
from __future__ import annotations

import pytest

from services.applications.user_confirmation import (
    UserConfirmationValidationError,
    _validate_confirmation_text,
    _validate_confirmation_url,
    _validate_confirmed_at,
    _validate_reference_number,
    _validate_request_id,
)


def test_valid_fields():
    assert _validate_request_id("user-confirm-1") == "user-confirm-1"
    assert _validate_confirmed_at("2026-12-25T12:00:00Z") == "2026-12-25T12:00:00Z"
    assert _validate_confirmed_at("2026-12-25T12:00:00z") == "2026-12-25T12:00:00z"
    assert _validate_confirmed_at("2026-12-25 12:00:00Z") == "2026-12-25 12:00:00Z"
    assert _validate_confirmed_at("2026-12-25T06:00:00-06:00") == "2026-12-25T06:00:00-06:00"
    assert _validate_confirmation_url("https://jobs.example.com/applied/123") == "https://jobs.example.com/applied/123"
    assert _validate_confirmation_text("  Your application was received.  ") == "Your application was received."
    assert _validate_reference_number("  REF-2026-0042  ") == "REF-2026-0042"


@pytest.mark.parametrize("bad_id", ["", " ", "-bad", "has space", "a" * 129, 123, None])
def test_rejects_invalid_request_id(bad_id):
    with pytest.raises(UserConfirmationValidationError, match="USER_CONFIRMATION_REQUEST_INVALID"):
        _validate_request_id(bad_id)


@pytest.mark.parametrize(
    "bad_ts",
    [
        "",
        "   ",
        "2026-12-25T12:00:00",
        "2026-12-25\ud80012:00:00Z",
        "2026-12-25\udfff12:00:00Z",
        "2026-12-25X12:00:00Z",
        "2026-12-25\u00a012:00:00Z",
        "2026-12-25",
        "not-a-date",
        "2026-12-25T12:00:00Z" + " " * 60,
        "2026-12-25T12:00:00Z\x85",
        "2026-12-25T12:00:00Z\u202e",
        None,
        123,
    ],
)
def test_rejects_invalid_or_naive_timestamp(bad_ts):
    with pytest.raises(UserConfirmationValidationError, match="USER_CONFIRMATION_TIMESTAMP_INVALID"):
        _validate_confirmed_at(bad_ts)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "ftp://example.com/confirm",
        "javascript:alert(1)",
        "https://user:pass@example.com/confirm",
        "https://example.com/has space",
        "https://example.com/back\\slash",
        "https://example.com/ctrl\nline",
        "https:///missing-host",
        "https://./confirm",
        "https://../confirm",
        "https://.../confirm",
        "https://example.com:99999/confirm",
        "https://example.com:0/confirm",
        "https://example.com:abc/confirm",
        "https://example.com:/confirm",
        "https://example.com/" + "a" * 2040,
        " " + "https://example.com/ok" + " " * 2040,
        "https://example.com/c1\x9b",
        "https://example.com/bidi\u202e",
        "https://example.com/iso\u2066",
        "https://[abc",
        "https://[zzz]/x",
        "https://example.com\uff03host/x",
        "https://example.com/ok\n",
        "https://example.com/\ud800",
        None,
        42,
    ],
)
def test_rejects_invalid_confirmation_url(bad_url):
    with pytest.raises(UserConfirmationValidationError, match="USER_CONFIRMATION_URL_INVALID"):
        _validate_confirmation_url(bad_url)


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "   ",
        "a\x00b",
        "line1\nline2",
        "line1\rline2",
        "tab\there",
        "bell\x07",
        "esc\x1b[31m",
        "c1\x85text",
        "bidi\u202etext",
        "lone\ud800surrogate",
        "rlm\u200ftext",
        "x" * 2001,
        " " + "x" * 2000,
        None,
        99,
    ],
)
def test_rejects_invalid_confirmation_text(bad_text):
    with pytest.raises(UserConfirmationValidationError, match="USER_CONFIRMATION_TEXT_INVALID"):
        _validate_confirmation_text(bad_text)


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "   ",
        "REF\n1",
        "REF-1\n",
        "\rREF-1",
        "REF\x001",
        "REF\x851",
        "REF\u202e1",
        "REF\ud8001",
        "R" * 129,
        " " + "R" * 128,
        None,
        7,
    ],
)
def test_rejects_invalid_reference_number(bad_ref):
    with pytest.raises(UserConfirmationValidationError, match="USER_CONFIRMATION_REFERENCE_INVALID"):
        _validate_reference_number(bad_ref)
