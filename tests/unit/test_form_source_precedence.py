"""Offline decision-table contracts for form source precedence."""

import pytest

from services.applications.form_source_precedence import (
    MANUAL_REVIEW_REQUIRED,
    OCR_FALLBACK_ELIGIBLE,
    SOURCE_DATA_AVAILABLE,
    decide_form_source_precedence,
)


SOURCES = ("dom", "accessibility", "provider_metadata")
IDENTITY = {
    "provider_id": "provider-a",
    "form_id": "form-a",
    "form_revision": 3,
    "control_id": "control-a",
    "control_revision": 7,
    "observation_id": "observation-a",
    "complete": True,
    "current": True,
}


def _attestation(source, availability="ABSENT", **changes):
    return {
        "source": source,
        "availability": availability,
        **IDENTITY,
        **changes,
    }


def _decide(attestations=None, capability=True):
    if attestations is None:
        attestations = {source: _attestation(source) for source in SOURCES}
    return decide_form_source_precedence(
        dom_attestation=attestations.get("dom"),
        accessibility_attestation=attestations.get("accessibility"),
        provider_metadata_attestation=attestations.get("provider_metadata"),
        trusted_server_ocr_capability=capability,
    )


def test_three_distinct_current_absences_and_trusted_capability_are_eligible():
    assert _decide() == OCR_FALLBACK_ELIGIBLE


@pytest.mark.parametrize("source", SOURCES)
def test_each_usable_source_prevents_ocr(source):
    attestations = {name: _attestation(name) for name in SOURCES}
    attestations[source] = _attestation(source, "USABLE")

    assert _decide(attestations) == SOURCE_DATA_AVAILABLE


@pytest.mark.parametrize(
    ("source", "change"),
    [
        ("dom", {"form_id": "other-form"}),
        ("accessibility", {"control_id": "other-control"}),
        ("provider_metadata", {"observation_id": "older-observation"}),
        ("dom", {"provider_id": "other-provider"}),
        ("accessibility", {"form_revision": 2}),
        ("provider_metadata", {"control_revision": 6}),
        ("dom", {"complete": False}),
        ("accessibility", {"current": False}),
        ("provider_metadata", {"form_revision": True}),
        ("dom", {"control_revision": 0}),
    ],
)
def test_wrong_identity_revision_or_observation_bounds_require_manual_review(
    source, change,
):
    attestations = {name: _attestation(name) for name in SOURCES}
    attestations[source] = _attestation(source, **change)

    assert _decide(attestations) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize("source", SOURCES)
def test_missing_attestation_requires_manual_review(source):
    attestations = {name: _attestation(name) for name in SOURCES if name != source}

    assert _decide(attestations) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize(
    "change",
    [
        {"source": "dom"},
        {"availability": "UNAVAILABLE"},
        {"availability": "PARTIAL"},
        {"availability": "UNOBSERVED"},
        {"availability": "CONTRADICTORY"},
        {"availability": []},
        {"complete": None},
        {"current": 1},
        {"unrecognized": "contradictory extra evidence"},
    ],
)
def test_duplicate_unavailable_partial_or_malformed_attestation_requires_manual_review(
    change,
):
    attestations = {name: _attestation(name) for name in SOURCES}
    attestations["accessibility"] = {
        **_attestation("accessibility"),
        **change,
    }

    assert _decide(attestations) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize("capability", [False, None, 0, 1, "true", {}])
def test_missing_or_nonliteral_trusted_capability_blocks_ocr(capability):
    assert _decide(capability=capability) == MANUAL_REVIEW_REQUIRED


def test_missing_or_nonliteral_capability_requires_manual_review_even_with_source_data():
    attestations = {name: _attestation(name) for name in SOURCES}
    attestations["dom"] = _attestation("dom", "USABLE")

    assert _decide(attestations, capability=None) == MANUAL_REVIEW_REQUIRED


def test_omitted_attestations_and_capability_require_manual_review():
    assert decide_form_source_precedence() == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize(
    "missing_key",
    [
        "source",
        "availability",
        "provider_id",
        "form_id",
        "form_revision",
        "control_id",
        "control_revision",
        "observation_id",
        "complete",
        "current",
    ],
)
def test_missing_attestation_bound_requires_manual_review(missing_key):
    attestations = {name: _attestation(name) for name in SOURCES}
    attestations["dom"].pop(missing_key)

    assert _decide(attestations) == MANUAL_REVIEW_REQUIRED


def test_attestation_values_are_not_returned():
    result = _decide()

    assert result == OCR_FALLBACK_ELIGIBLE
    assert isinstance(result, str)
    assert result not in IDENTITY.values()
