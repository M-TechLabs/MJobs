"""Offline parity contracts across ATS detection, routes, and adapter surfaces.

These tests verify alignment between ``services.ats_detection.detector``,
``services.applications.provider_registry``, and
``services.applications.form_review_providers`` using only local synthetic
inputs.
"""
from __future__ import annotations

from subprocess import Popen
from unittest.mock import patch

import pytest

from services.applications.form_review_providers import analyze_application_form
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
)

STATIC_FORM_PROVIDERS = frozenset({
    "ashby",
    "breezy",
    "dayforce",
    "greenhouse",
    "icims",
    "jobvite",
    "lever",
    "oracle_taleo",
    "recruitee",
    "successfactors",
    "workday",
})
DOM_ONLY_FORM_PROVIDERS = frozenset({"smartrecruiters", "teamtailor", "workable"})
ROUTE_ONLY_PROVIDERS = frozenset({"bamboohr"})
# generic_html is metadata-only for static HTML since PR #1544 (issue #123, MJ-REQ-122.A10).
GENERIC_METADATA_PROVIDERS = frozenset({"generic_html"})
MOCK_UPLOAD_PROVIDERS = frozenset({
    "ashby", "breezy", "greenhouse", "lever", "recruitee", "smartrecruiters", "workable",
})
DOM_VALIDATE_PROVIDERS = frozenset({
    "ashby", "breezy", "greenhouse", "lever", "recruitee", "smartrecruiters", "workable", "workday",
})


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
        STATIC_FORM_PROVIDERS | DOM_ONLY_FORM_PROVIDERS | ROUTE_ONLY_PROVIDERS | GENERIC_METADATA_PROVIDERS
    ) == set(providers())

    adapter = get_provider(provider)
    assert adapter is not None
    declared = capabilities(provider)
    assert declared is not None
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
    elif provider in GENERIC_METADATA_PROVIDERS:
        assert declared["form_metadata_extraction"] is True
        assert declared["bounded_control_recognition"] is True
        assert callable(getattr(adapter, "recognize_controls", None))
        assert report["status"] == "REVIEW_REQUIRED"
        assert report["reason"] == "FORM_REQUIRES_HUMAN_REVIEW"
        assert len(report["fields"]) >= 1
        assert all(field["review_reason"] for field in report["fields"])
    else:
        assert provider in ROUTE_ONLY_PROVIDERS
        assert declared["form_metadata_extraction"] is False
        assert report == {
            "status": "REVIEW_REQUIRED",
            "reason": "FORM_SEMANTICS_UNSUPPORTED",
            "fields": [],
        }

    assert declared.get("mock_fixture_upload", False) is (
        provider in MOCK_UPLOAD_PROVIDERS
    )
    if provider in MOCK_UPLOAD_PROVIDERS:
        assert callable(getattr(adapter, "upload_mock_fixture_documents", None))
    assert callable(getattr(adapter, "validate_page", None)) is (
        provider in DOM_VALIDATE_PROVIDERS
    )
