import pytest

from services.applications.confirmation_detection import is_application_confirmation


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
