import pytest

from services.applications.confirmation_detection import (
    MAX_CONFIRMATION_TEXT,
    detect_confirmation_indicators,
    extract_confirmation_capture,
    extract_confirmation_reference,
    is_application_confirmation,
    validate_confirmation_capture,
)


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for applying",
        "Application received",
        "We've received your application",
        "confirmation ID",
        "application reference",
    ],
)
def test_exact_requirement_indicators_are_detected(text):
    assert is_application_confirmation(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "Your application is still being processed",
        "We could not confirm your application",
        "Thank you for applying, but your application failed",
        "Application received yesterday",
        "The confirmation ID is ABC-123",
        "Application reference: ABC-123",
        "prefix Thank you for applying",
        "Thank you for applying suffix",
        "Thank you for applying.",
        "",
        "   ",
        None,
        42,
        ["Application received"],
    ],
)
def test_non_exact_or_invalid_inputs_fail_closed(text):
    assert is_application_confirmation(text) is False


@pytest.mark.parametrize(
    "text",
    [
        "  THANK YOU   FOR APPLYING  ",
        "Application\nreceived",
        "We've\treceived your application",
    ],
)
def test_case_and_whitespace_variants_of_exact_indicators_are_detected(text):
    assert is_application_confirmation(text) is True


ORIGIN = "http://127.0.0.1:8765"
CONFIRMATION_URL = ORIGIN + "/ats/submit/role-144"
TIMESTAMP = "2026-11-09T15:00:00+00:00"
REFERENCE = "MOCK-144-ref"
PAGE_TEXT = (
    "Your application has been submitted.\n"
    "Thank you for applying. Application received.\n"
    "Application reference: MOCK-144-ref\n"
)


def valid_capture(**overrides):
    record = {
        "timestamp": TIMESTAMP,
        "confirmation_url": CONFIRMATION_URL,
        "confirmation_text": PAGE_TEXT,
        "reference_number": REFERENCE,
    }
    record.update(overrides)
    return record


def test_page_level_detection_extracts_indicators_from_surrounding_text():
    assert detect_confirmation_indicators(PAGE_TEXT) == (
        "thank you for applying",
        "application received",
        "application reference",
    )


@pytest.mark.parametrize(
    ("page_text", "indicator"),
    [
        ("Welcome! Thank you for applying to our team.", "thank you for applying"),
        ("Status: Application received for the role.", "application received"),
        ("We\u2019ve received your application. We will be in touch.",
         "we've received your application"),
        ("Your confirmation ID is below.", "confirmation id"),
        ("Please keep your application reference for your records.",
         "application reference"),
    ],
)
def test_each_indicator_is_detected_inside_realistic_page_text(page_text, indicator):
    assert detect_confirmation_indicators(page_text) == (indicator,)


def test_indicator_order_follows_first_appearance():
    text = "Application reference: ABC-1. Thank you for applying. Confirmation ID: ABC-1."
    assert detect_confirmation_indicators(text) == (
        "application reference",
        "thank you for applying",
        "confirmation id",
    )


@pytest.mark.parametrize(
    "text",
    [
        "Your application is still being processed.",
        "We could not confirm your application.",
        "We cannot confirm your application. Application received.",
        "Application received, but submission failed.",
        "Confirmation ID not found.",
        "Confirmation ID unavailable.",
        "No application received: MOCK-144-ref",
        "We have not received your application.",
        "We haven't received your application.",
        "Thank you for applying. Your application is pending.",
        "Thank you for applying. Please try again later.",
        "reapplication received something",
        "",
        "   ",
        None,
        42,
        ["Thank you for applying"],
        "Thank you for applying" + " x" * (MAX_CONFIRMATION_TEXT + 1),
    ],
)
def test_page_level_detection_fails_closed_for_negative_ambiguous_or_invalid_text(text):
    assert detect_confirmation_indicators(text) == ()


@pytest.mark.parametrize(
    "text",
    [
        "Your application has not yet been confirmed. Thank you for applying",
        "Your application has not yet been confirmed. Application received.",
        "Application received. Unfortunately, you were not selected.",
        "Thank you for applying. We regret to inform you that the position was filled.",
        "Thank you for applying for our newsletter!",
        "Thank you for applying to our newsletter. Confirmation ID: MOCK-144-ref",
        "Newsletter: Application received? Learn more.",
        "FAQ: What does Application received mean? Thank you for applying.",
        "Frequently asked questions: How do I find my confirmation ID? "
        "Application reference: MOCK-144-ref",
        "Frequently asked questions: Application received means your application "
        "was submitted. Thank you for applying.",
        "Help article: Your confirmation ID appears after you submit. "
        "Application reference: MOCK-144-ref",
        "This page means your application was received. Application received.",
        "Thank you for applying for our updates.",
        "Application received? Check your email.",
        "How do I know my application was received?",
        "You will receive an email confirmation after you apply. "
        "Application received. Application reference: MOCK-144-ref",
    ],
)
def test_negated_refusal_newsletter_and_faq_pages_are_not_confirmed(text):
    assert detect_confirmation_indicators(text) == ()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Application reference: MOCK-144-ref", "MOCK-144-ref"),
        ("Confirmation ID: ABC-123", "ABC-123"),
        ("confirmation id:ABC-1", "ABC-1"),
        ("Confirmation number is REF_9", "REF_9"),
        ("Reference number ABC-9", "ABC-9"),
        ("Reference: ABC-9", "ABC-9"),
        ("Application reference is REF-123.", "REF-123"),
        (
            "Application reference: REF-1. Reference number: ref-1.",
            "REF-1",
        ),
    ],
)
def test_labeled_reference_is_extracted_from_bounded_text(text, expected):
    assert extract_confirmation_reference(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Thank you for applying.",
        "Application reference: ",
        "Application reference is required.",
        "Application reference: one value. Confirmation ID: another value.",
        "Application reference is pending.",
        "Application reference: MOCK-1" + " x" * (MAX_CONFIRMATION_TEXT + 1),
        None,
        42,
        ["Application reference: ABC-1"],
    ],
)
def test_reference_extraction_fails_closed_when_missing_conflicting_or_invalid(text):
    assert extract_confirmation_reference(text) is None


def test_observed_reference_must_be_safe_and_present_as_a_whole_token():
    assert extract_confirmation_reference(
        "Application reference: MOCK-144-ref", observed_reference="MOCK-144-ref"
    ) == "MOCK-144-ref"
    assert extract_confirmation_reference(
        "Application reference: MOCK-144-ref", observed_reference="MOCK-144"
    ) is None
    assert extract_confirmation_reference(
        "Application reference: MOCK-144-ref.extra", observed_reference="MOCK-144-ref"
    ) is None
    assert extract_confirmation_reference(
        "Application reference: ABC-1", observed_reference="MOCK-absent"
    ) is None
    assert extract_confirmation_reference(
        "Application reference: ABC-1", observed_reference="bad value"
    ) is None
    for invalid in ("MOCK 144", "", "MOCK-144!", "MOCK-144-ref " + "x" * 128, 42):
        assert extract_confirmation_reference(
            "Application reference: MOCK-144-ref", observed_reference=invalid
        ) is None


@pytest.mark.parametrize(
    "token",
    ["applying", "received", "confirmation", "application", "thank", "you",
     "submitted", "status"],
)
def test_generic_reference_tokens_are_rejected_even_when_labelled(token):
    text = f"Thank you for applying. Application reference: {token}"

    assert extract_confirmation_reference(
        f"Application reference: {token}", observed_reference=token
    ) is None
    assert extract_confirmation_reference(f"Application reference: {token}") is None
    assert validate_confirmation_capture(
        valid_capture(confirmation_text=text, reference_number=token),
        observed_reference=token,
    ) is None
    assert extract_confirmation_capture(
        text,
        confirmation_url=CONFIRMATION_URL,
        timestamp=TIMESTAMP,
        observed_reference=token,
    ) is None


def test_unlabelled_or_missing_observed_reference_is_rejected():
    unlabelled = "Thank you for applying. MOCK-144-ref"
    assert extract_confirmation_reference(
        unlabelled, observed_reference=REFERENCE
    ) is None
    assert validate_confirmation_capture(
        valid_capture(confirmation_text=unlabelled), observed_reference=REFERENCE
    ) is None
    assert validate_confirmation_capture(valid_capture()) is None
    assert validate_confirmation_capture(
        valid_capture(), observed_reference=None
    ) is None
    assert extract_confirmation_capture(
        PAGE_TEXT,
        confirmation_url=CONFIRMATION_URL,
        timestamp=TIMESTAMP,
        observed_reference=None,
    ) is None


def test_overlong_reference_token_is_not_truncated():
    token128 = "MOCK-1" + "A" * 122
    token129 = token128 + "B"
    assert len(token128) == 128
    assert len(token129) == 129
    for suffix in ("", "."):
        text = f"Application reference: {token129}{suffix}"
        assert extract_confirmation_reference(
            text, observed_reference=token128
        ) is None
        assert extract_confirmation_reference(text) is None
        assert validate_confirmation_capture(
            valid_capture(confirmation_text=text, reference_number=token128),
            observed_reference=token128,
        ) is None
        assert extract_confirmation_capture(
            f"Thank you for applying. {text}",
            confirmation_url=CONFIRMATION_URL,
            timestamp=TIMESTAMP,
            observed_reference=token128,
        ) is None


def test_concatenated_confirmation_id_label_does_not_match_a_reference():
    assert extract_confirmation_reference(
        "confirmation idABC-1", observed_reference="ABC-1"
    ) is None
    assert extract_confirmation_reference(
        "confirmation idABC-1", observed_reference="ABC"
    ) is None
    text = "Thank you for applying. confirmation idABC-1"
    assert validate_confirmation_capture(
        valid_capture(confirmation_text=text, reference_number="ABC-1"),
        observed_reference="ABC-1",
    ) is None
    assert extract_confirmation_capture(
        text,
        confirmation_url=CONFIRMATION_URL,
        timestamp=TIMESTAMP,
        observed_reference="ABC-1",
    ) is None


def test_conflicting_labelled_references_are_ambiguous_and_not_confirmed():
    text = (
        "Thank you for applying. Application received. "
        "Application reference: MOCK-144-ref. Confirmation ID: OTHER-999."
    )
    assert detect_confirmation_indicators(text) == (
        "thank you for applying", "application received", "application reference",
        "confirmation id",
    )
    assert extract_confirmation_reference(
        text, observed_reference=REFERENCE
    ) is None
    assert validate_confirmation_capture(
        valid_capture(confirmation_text=text), observed_reference=REFERENCE
    ) is None
    assert extract_confirmation_capture(
        text,
        confirmation_url=CONFIRMATION_URL,
        timestamp=TIMESTAMP,
        observed_reference=REFERENCE,
    ) is None


def test_validate_capture_preserves_all_four_fields_and_tolerates_extra_receipt_keys():
    record = valid_capture(
        application_id="app-1",
        receipt=REFERENCE,
        submission_count=1,
    )

    capture = validate_confirmation_capture(
        record,
        observed_reference=REFERENCE,
        allowed_url=lambda url: url == CONFIRMATION_URL,
    )

    assert capture == valid_capture()
    assert list(capture) == [
        "timestamp",
        "confirmation_url",
        "confirmation_text",
        "reference_number",
    ]


@pytest.mark.parametrize(
    "field",
    ["timestamp", "confirmation_url", "confirmation_text", "reference_number"],
)
def test_missing_capture_field_fails_closed(field):
    record = valid_capture()
    del record[field]
    assert validate_confirmation_capture(
        record, observed_reference=REFERENCE
    ) is None


@pytest.mark.parametrize(
    "record",
    [
        None,
        [],
        "Application received",
        {"timestamp": TIMESTAMP},
    ],
)
def test_non_mapping_or_incomplete_capture_fails_closed(record):
    assert validate_confirmation_capture(
        record, observed_reference=REFERENCE
    ) is None


@pytest.mark.parametrize(
    "timestamp",
    [
        None,
        144,
        "",
        "not-a-timestamp",
        "2026-11-09T15:00:00",
        "2026-11-09T15:00:00+00:60",
        "2026-11-09T15:00:00+24:00",
        "2026-11-09T15:00:00zz",
        "2026-11-09T15:00:00+00:00z",
        " 2026-11-09T15:00:00Z",
        "2026-11-09T15:00:00Z ",
    ],
)
def test_invalid_capture_timestamp_fails_closed(timestamp):
    assert validate_confirmation_capture(
        valid_capture(timestamp=timestamp), observed_reference=REFERENCE
    ) is None


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-11-09T15:00:00Z",
        "2026-11-09T15:00:00z",
        "2026-11-09T15:00:00.123456+02:30",
        "2026-11-09T15:00:00-05:00",
    ],
)
def test_valid_timezone_aware_capture_timestamp_is_preserved(timestamp):
    capture = validate_confirmation_capture(
        valid_capture(timestamp=timestamp), observed_reference=REFERENCE
    )
    assert capture is not None
    assert capture["timestamp"] == timestamp


@pytest.mark.parametrize(
    "url",
    [
        None,
        42,
        "",
        "ftp://127.0.0.1:8765/ats/submit/role-144",
        "javascript:alert(1)",
        "https://user:pass@example.test/thanks",
        "http://127.0.0.1:8765/ats/submit/role-144 ",
        " http://127.0.0.1:8765/ats/submit/role-144",
        "http://127.0.0.1:8765/ats/submit/role 144",
        "http://127.0.0.1:8765/ats/submit/role-144\t",
        "http://127.0.0.1:8765/ats/submit/role-144\n",
        "http://127.0.0.1:8765/ats/submit/role-144\r\nX: injected",
        "http://127.0.0.1:8765/ats/submit/role-144\u00a0",
        "http://127.0.0.1:8765\\@example.test/thanks",
        "not a url",
        "https:///missing-host",
    ],
)
def test_invalid_capture_url_fails_closed(url):
    assert validate_confirmation_capture(
        valid_capture(confirmation_url=url), observed_reference=REFERENCE
    ) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8765/ats/submit/role 144",
        "http://127.0.0.1:8765/ats/submit/role-144\r\nLocation: https://example.test",
        "http://127.0.0.1:8765/ats/submit/role-144\n",
        "http://127.0.0.1:8765/ats/submit/role-144\t",
    ],
)
def test_control_or_whitespace_url_is_not_confirmed(url):
    assert extract_confirmation_capture(
        PAGE_TEXT,
        confirmation_url=url,
        timestamp=TIMESTAMP,
        observed_reference=REFERENCE,
    ) is None


def test_allowed_url_predicate_must_explicitly_allow_the_confirmation_url():
    assert validate_confirmation_capture(
        valid_capture(), observed_reference=REFERENCE,
        allowed_url=lambda url: url == CONFIRMATION_URL
    ) is not None
    assert validate_confirmation_capture(
        valid_capture(), observed_reference=REFERENCE,
        allowed_url=lambda url: False
    ) is None
    assert validate_confirmation_capture(
        valid_capture(), observed_reference=REFERENCE,
        allowed_url=lambda url: "yes"
    ) is None

    def fail(url):
        raise RuntimeError("lookup failed")

    assert validate_confirmation_capture(
        valid_capture(), observed_reference=REFERENCE, allowed_url=fail
    ) is None
    assert validate_confirmation_capture(
        valid_capture(), observed_reference=REFERENCE,
        allowed_url="not-callable"
    ) is None


@pytest.mark.parametrize(
    "text",
    [
        None,
        42,
        "",
        "   ",
        "Your application is still being processed.",
        "Application received, but submission failed.",
        "Your application has been submitted.",
        "Thank you for applying." + " x" * (MAX_CONFIRMATION_TEXT + 1),
    ],
)
def test_capture_text_requires_positive_bounded_confirmation_indicator(text):
    assert validate_confirmation_capture(
        valid_capture(confirmation_text=text), observed_reference=REFERENCE
    ) is None


@pytest.mark.parametrize(
    "reference",
    [
        None,
        42,
        "",
        "MOCK 144",
        "MOCK-144!",
        "MOCK-144.",
        "OTHER-999",
        "MOCK-144-ref " + "x" * 128,
    ],
)
def test_capture_reference_must_be_safe_and_present_in_text(reference):
    assert validate_confirmation_capture(
        valid_capture(reference_number=reference), observed_reference=REFERENCE
    ) is None


def test_capture_reference_must_match_supplied_observed_reference():
    assert validate_confirmation_capture(
        valid_capture(), observed_reference="MOCK-other-1"
    ) is None
    assert validate_confirmation_capture(
        valid_capture(), observed_reference=42
    ) is None


def test_extract_capture_from_page_text_returns_only_the_validated_four_fields():
    capture = extract_confirmation_capture(
        PAGE_TEXT,
        confirmation_url=CONFIRMATION_URL,
        timestamp=TIMESTAMP,
        observed_reference=REFERENCE,
        allowed_url=lambda url: url == CONFIRMATION_URL,
    )

    assert capture == valid_capture()

    observed = extract_confirmation_capture(
        "Thank you for applying. Reference: ABC-999.",
        confirmation_url=CONFIRMATION_URL,
        timestamp=TIMESTAMP,
        observed_reference="ABC-999",
    )
    assert observed["reference_number"] == "ABC-999"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"page_text": "Your application is still being processed."},
        {"page_text": "Thank you for applying. Please try again later."},
        {"page_text": "Thank you for applying."},
        {"page_text": PAGE_TEXT, "timestamp": "2026-11-09T15:00:00"},
        {"page_text": PAGE_TEXT, "confirmation_url": "javascript:alert(1)"},
        {"page_text": PAGE_TEXT, "allowed_url": lambda url: False},
        {"page_text": PAGE_TEXT, "observed_reference": "MOCK-144-ref.extra"},
    ],
)
def test_extract_capture_fails_closed_on_any_invalid_or_missing_field(kwargs):
    allowed = kwargs.pop("allowed_url", None)
    page_text = kwargs.pop("page_text")
    observed = (kwargs["observed_reference"]
                if "observed_reference" in kwargs else REFERENCE)
    assert extract_confirmation_capture(
        page_text,
        confirmation_url=kwargs.get("confirmation_url", CONFIRMATION_URL),
        timestamp=kwargs.get("timestamp", TIMESTAMP),
        observed_reference=observed,
        allowed_url=allowed,
    ) is None
