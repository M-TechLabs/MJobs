"""Offline decision-table contracts for form source precedence."""

import pytest

from services.applications.form_source_precedence import (
    MANUAL_REVIEW_REQUIRED,
    OCR_FALLBACK_ELIGIBLE,
    SOURCE_DATA_AVAILABLE,
    decide_form_source_precedence,
    derive_form_source_precedence,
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


SAFE_FIELD = {
    "id": "email",
    "name": "email",
    "type": "email",
    "required": True,
    "review_reason": None,
}
STRUCTURED_ANALYSIS = {
    "status": "ANALYZED",
    "reason": None,
    "fields": [SAFE_FIELD],
}
EMPTY_ANALYSIS = {"status": "ANALYZED", "reason": None, "fields": []}


def _derive(
    analysis=STRUCTURED_ANALYSIS,
    *,
    dom_available=None,
    accessibility_available=None,
    capability=False,
    provider_id="provider-a",
    form_id="form-a",
    observation_id="observation-a",
):
    return derive_form_source_precedence(
        analysis,
        provider_id=provider_id,
        form_id=form_id,
        observation_id=observation_id,
        dom_available=dom_available,
        accessibility_available=accessibility_available,
        trusted_server_ocr_capability=capability,
    )


@pytest.mark.parametrize("dom", [None, "USABLE", "ABSENT"])
@pytest.mark.parametrize("accessibility", [None, "USABLE", "ABSENT"])
@pytest.mark.parametrize("capability", [False, True])
def test_structured_fields_block_ocr_with_or_without_other_source_observations(
    dom, accessibility, capability,
):
    assert _derive(
        dom_available=dom,
        accessibility_available=accessibility,
        capability=capability,
    ) == SOURCE_DATA_AVAILABLE


def test_partial_or_ambiguous_fields_still_block_ocr():
    analysis = {
        "status": "REVIEW_REQUIRED",
        "reason": "FORM_REQUIRES_HUMAN_REVIEW",
        "fields": [{**SAFE_FIELD, "review_reason": "AMBIGUOUS_FIELD"}],
    }

    assert _derive(analysis, dom_available="ABSENT",
                   accessibility_available="ABSENT", capability=True) == SOURCE_DATA_AVAILABLE


def test_empty_form_is_ocr_eligible_only_when_every_source_is_observed_absent():
    assert _derive(
        EMPTY_ANALYSIS, dom_available="ABSENT",
        accessibility_available="ABSENT", capability=True,
    ) == OCR_FALLBACK_ELIGIBLE


@pytest.mark.parametrize(
    ("dom", "accessibility"),
    [(None, "ABSENT"), ("ABSENT", None), (None, None)],
)
def test_unobserved_dom_or_accessibility_never_makes_an_empty_form_ocr_eligible(
    dom, accessibility,
):
    assert _derive(
        EMPTY_ANALYSIS, dom_available=dom,
        accessibility_available=accessibility, capability=True,
    ) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize("capability", [False, None, 0, 1, "true", {}])
def test_empty_form_requires_literal_true_ocr_capability(capability):
    assert _derive(
        EMPTY_ANALYSIS, dom_available="ABSENT",
        accessibility_available="ABSENT", capability=capability,
    ) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize(
    ("dom", "accessibility"),
    [("USABLE", "ABSENT"), ("ABSENT", "USABLE")],
)
def test_empty_static_metadata_with_usable_rendered_source_blocks_ocr(dom, accessibility):
    assert _derive(
        EMPTY_ANALYSIS, dom_available=dom,
        accessibility_available=accessibility, capability=True,
    ) == SOURCE_DATA_AVAILABLE


@pytest.mark.parametrize(
    "reason",
    [
        "CHALLENGE_PROTECTED",
        "NO_FORM",
        "AMBIGUOUS_FORM",
        "INVALID_FORM_METADATA",
        "ANALYSIS_FAILED",
        "DOM_INSPECTION_REQUIRED",
        "WORKDAY_DYNAMIC_SEMANTICS_UNOBSERVED",
    ],
)
def test_review_blocked_analysis_never_becomes_ocr_eligible(reason):
    analysis = {"status": "REVIEW_REQUIRED", "reason": reason, "fields": []}

    assert _derive(
        analysis, dom_available="ABSENT",
        accessibility_available="ABSENT", capability=True,
    ) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize(
    "analysis",
    [
        None,
        {},
        {"status": "UNKNOWN", "reason": None, "fields": []},
        {"status": "ANALYZED", "reason": "FORM_REQUIRES_HUMAN_REVIEW", "fields": []},
        {"status": "REVIEW_REQUIRED", "reason": None, "fields": []},
        {"status": "ANALYZED", "reason": None, "fields": [], "extra": True},
        {"status": "ANALYZED", "reason": None, "fields": ()},
        {"status": "ANALYZED", "reason": None, "fields": [None]},
        {"status": "ANALYZED", "reason": None, "fields": [{**SAFE_FIELD, "value": "private"}]},
        {"status": "ANALYZED", "reason": None,
         "fields": [{key: value for key, value in SAFE_FIELD.items() if key != "type"}]},
        {"status": "ANALYZED", "reason": None, "fields": [{**SAFE_FIELD, "required": 1}]},
        {"status": "ANALYZED", "reason": None, "fields": [{**SAFE_FIELD, "type": 1}]},
        {"status": "ANALYZED", "reason": None, "fields": [{**SAFE_FIELD, "id": 1}]},
        {"status": "ANALYZED", "reason": None, "fields": [SAFE_FIELD] * 101},
        {"status": "ANALYZED", "reason": "lowercase", "fields": []},
        {"status": "ANALYZED", "reason": "A" * 81, "fields": []},
        {"status": "ANALYZED", "reason": 7, "fields": []},
        {"status": "ANALYZED", "reason": None,
         "fields": [{**SAFE_FIELD, "review_reason": "lowercase"}]},
    ],
)
def test_malformed_or_ambiguous_analysis_requires_manual_review(analysis):
    assert _derive(
        analysis, dom_available="ABSENT",
        accessibility_available="ABSENT", capability=True,
    ) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize(
    ("dom", "accessibility"),
    [
        ("PARTIAL", "ABSENT"),
        ("ABSENT", "PARTIAL"),
        ("UNAVAILABLE", "ABSENT"),
        ({"contradictory": True}, "ABSENT"),
        ("ABSENT", ["ABSENT"]),
        (True, "ABSENT"),
    ],
)
def test_contradictory_source_observation_requires_manual_review_even_with_fields(
    dom, accessibility,
):
    assert _derive(
        dom_available=dom,
        accessibility_available=accessibility,
        capability=True,
    ) == MANUAL_REVIEW_REQUIRED


@pytest.mark.parametrize(
    "identity",
    [
        {"provider_id": ""},
        {"provider_id": " provider-a"},
        {"form_id": None},
        {"form_id": "form-a "},
        {"observation_id": 7},
        {"observation_id": " observation-a"},
    ],
)
def test_invalid_observation_identity_requires_manual_review(identity):
    assert _derive(capability=True, **identity) == MANUAL_REVIEW_REQUIRED


def test_nonliteral_ocr_capability_requires_manual_review_even_with_structured_fields():
    assert _derive(capability=None) == MANUAL_REVIEW_REQUIRED
