"""Offline parity contracts across ATS detection, routes, and adapter capabilities.

These tests verify alignment between ``services.ats_detection.detector``,
``services.applications.provider_registry``, and
``services.applications.form_review_providers`` using only local synthetic
inputs, and distinguish dimensions actually exercised offline from
registry-level fail-closed capability claims.
"""
from __future__ import annotations

import json
from subprocess import Popen
from unittest.mock import patch

import pytest

from services.applications.form_review_providers import (
    analyze_application_form,
    normalize_application_route,
)
from services.applications.provider_registry import (
    capabilities,
    get_provider,
    normalize_route,
    providers,
)
from services.ats_detection.detector import KNOWN_ATS_PROVIDERS, detect_ats
from tests.unit.test_application_adapter_contract import (
    CANONICAL_ROUTES,
    CONTROLLED_FORM,
    PRIVATE_PROMPT,
    PRIVATE_VALUE,
)

STATIC_FORM_PROVIDERS = frozenset({
    "ashby",
    "breezy",
    "greenhouse",
    "icims",
    "lever",
    "recruitee",
    "workday",
})
DOM_ONLY_FORM_PROVIDERS = frozenset({"smartrecruiters", "teamtailor", "workable"})
ROUTE_ONLY_PROVIDERS = frozenset({"bamboohr", "generic_html"})
MOCK_UPLOAD_PROVIDERS = frozenset({"greenhouse", "lever"})
DOM_VALIDATE_PROVIDERS = frozenset({"greenhouse", "lever", "recruitee", "workday"})

SEVEN_DIMENSIONS = (
    "ATS detection",
    "navigation",
    "field fill",
    "upload",
    "question handling",
    "validation",
    "confirmation",
)


def test_detector_and_application_registry_provider_parity():
    registered = set(providers())
    assert registered == set(CANONICAL_ROUTES)
    assert registered - {"generic_html"} <= KNOWN_ATS_PROVIDERS
    assert "generic_html" not in KNOWN_ATS_PROVIDERS

    with (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    ):
        for provider, url in CANONICAL_ROUTES.items():
            detected = detect_ats(url)
            assert detected.application_supported is False
            if provider == "generic_html":
                assert detected.status == "NO_MATCH"
                assert detected.provider is None
            else:
                assert detected.status == "MATCH"
                assert detected.provider == provider


@pytest.mark.parametrize("provider", sorted(KNOWN_ATS_PROVIDERS - set(providers())))
def test_detection_only_providers_fail_closed_in_application_registry(provider):
    synthetic_url = "https://careers.example/jobs/1"
    assert get_provider(provider) is None
    assert capabilities(provider) is None
    assert normalize_route(provider, {"provider": provider, "url": synthetic_url}) is None
    assert analyze_application_form(
        provider, CONTROLLED_FORM, route_url=synthetic_url
    ) == {
        "status": "REVIEW_REQUIRED",
        "reason": "PROVIDER_UNSUPPORTED",
        "fields": [],
    }


@pytest.mark.parametrize("provider", providers())
def test_registry_capability_flags_match_adapter_surfaces_and_form_analysis(provider):
    assert (
        STATIC_FORM_PROVIDERS | DOM_ONLY_FORM_PROVIDERS | ROUTE_ONLY_PROVIDERS
    ) == set(providers())

    adapter = get_provider(provider)
    assert adapter is not None
    declared = capabilities(provider)
    assert declared == adapter.capabilities()
    assert all(isinstance(flag, bool) for flag in declared.values())

    with (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    ):
        report = analyze_application_form(
            provider, CONTROLLED_FORM, route_url=CANONICAL_ROUTES[provider]
        )

    if provider in STATIC_FORM_PROVIDERS:
        assert declared["form_metadata_extraction"] is True
        assert len(report["fields"]) >= 1
    elif provider in DOM_ONLY_FORM_PROVIDERS:
        assert declared["form_metadata_extraction"] is True
        assert callable(getattr(adapter, "analyze_page", None))
        assert report == {
            "status": "REVIEW_REQUIRED",
            "reason": "DOM_INSPECTION_REQUIRED",
            "fields": [],
        }
    else:
        assert provider in ROUTE_ONLY_PROVIDERS
        assert declared["form_metadata_extraction"] is False
        assert report == {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_SEMANTICS_UNSUPPORTED",
            "fields": [],
        }
        if provider == "generic_html":
            assert declared["bounded_control_recognition"] is True
            assert callable(getattr(adapter, "recognize_controls", None))

    assert declared.get("mock_fixture_upload", False) is (
        provider in MOCK_UPLOAD_PROVIDERS
    )
    if provider in MOCK_UPLOAD_PROVIDERS:
        assert callable(getattr(adapter, "upload_mock_fixture_documents", None))
    assert callable(getattr(adapter, "validate_page", None)) is (
        provider in DOM_VALIDATE_PROVIDERS
    )


@pytest.mark.parametrize("provider", providers())
def test_seven_dimensions_distinguish_exercised_behavior_from_registry_claims(provider):
    adapter = get_provider(provider)
    declared = capabilities(provider)
    route_url = CANONICAL_ROUTES[provider]

    with (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch("socket.socket", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    ):
        detected = detect_ats(route_url)
        normalized = normalize_application_route(provider, route_url)
        report = analyze_application_form(
            provider, CONTROLLED_FORM, route_url=route_url
        )

    serialized = json.dumps(report, sort_keys=True)
    dimension_status = {
        "ATS detection": (
            detected.status == ("NO_MATCH" if provider == "generic_html" else "MATCH")
            and detected.application_supported is False
        ),
        "navigation": (
            declared["route_normalization"] is True
            and normalized is not None
            and normalized["provider"] == provider
            and declared["live_form_interaction"] is False
        ),
        "field fill": (
            declared.get("autofill", False) is False
            and declared["live_form_interaction"] is False
            and PRIVATE_PROMPT not in serialized
            and PRIVATE_VALUE not in serialized
        ),
        "upload": (
            declared["document_upload"] is False
            and declared.get("mock_fixture_upload", False)
            is (provider in MOCK_UPLOAD_PROVIDERS)
        ),
        "question handling": (
            (
                declared.get("human_review_for_uncertainty") is True
                or declared.get("human_review_for_unknown_fields") is True
            )
            and report["status"] in {"ANALYZED", "REVIEW_REQUIRED"}
        ),
        "validation": (
            callable(getattr(adapter, "validate_page", None))
            is (provider in DOM_VALIDATE_PROVIDERS)
            and report["status"] in {"ANALYZED", "REVIEW_REQUIRED"}
        ),
        "confirmation": (
            declared["submission"] is False
            and declared.get("confirmation", False) is False
            and "submission" not in report
            and "confirmation" not in report
        ),
    }

    assert tuple(dimension_status) == SEVEN_DIMENSIONS
    assert all(dimension_status.values())
