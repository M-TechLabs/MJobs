"""Deterministic contract tests for the inspection-only Breezy adapter (#353).

These tests exercise only local route normalization, supplied markup and
value-free control metadata. They must never fetch a provider page, launch a
browser, upload a document, fill a form, submit an application or claim
confirmation.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import Popen
from unittest.mock import patch

import pytest

from services.applications.adapters.breezy import BreezyApplicationAdapter
from services.applications.form_analysis import analyze_controls
from services.applications.form_review_providers import analyze_application_form


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "breezy_application_form.html"
ROUTE = "https://acme.breezy.hr/p/389eb1b8c3ef-software-engineer"
PRIVATE_TEXTS = (
    "PRIVATE-BREEZY-EMAIL",
    "PRIVATE-BREEZY-CUSTOM-ANSWER",
    "Why do you want to work here?",
    "Tell us about your experience",
    "Describe your relevant experience",
)


def test_declares_only_inspection_and_review_capabilities():
    assert BreezyApplicationAdapter().capabilities() == {
        "route_normalization": True,
        "form_metadata_extraction": True,
        "human_review_for_uncertainty": True,
        "mock_fixture_field_fill": True,
        "mock_fixture_confirmation": True,
        "mock_fixture_upload": True,
        "document_upload": False,
        "live_form_interaction": False,
        "submission": False,
    }


@pytest.mark.parametrize("suffix", ("", "/apply", "/apply?source=fixture"))
@pytest.mark.parametrize("position", ("389eb1b8c3ef", "123e4567-e89b-12d3-a456-426614174000"))
def test_fixture_route_normalizes_without_accepting_untrusted_shapes(suffix, position):
    adapter = BreezyApplicationAdapter()
    url = f"https://Acme.breezy.hr/p/{position}-Software-Engineer{suffix}"
    normalized = adapter.normalize_route({
        "provider": "BREEZY",
        "tenant": "ACME",
        "requisition": position.upper(),
        "url": url,
    })
    assert normalized == {
        "provider": "breezy",
        "tenant": "acme",
        "requisition": position,
        "url": f"https://acme.breezy.hr/p/{position}-software-engineer",
    }

    rejected = (
        {"provider": "lever", "url": normalized["url"]},
        {"provider": "breezy", "url": normalized["url"].replace("https://", "http://", 1)},
        {"provider": "breezy", "url": normalized["url"].replace("https://", "https://user@", 1)},
        {"provider": "breezy", "url": normalized["url"] + "#apply"},
        {"provider": "breezy", "url": normalized["url"], "tenant": "other"},
        {"provider": "breezy", "url": normalized["url"], "requisition": "deadbeef0000"},
    )
    for route in rejected:
        assert adapter.normalize_route(route) is None


def test_fixture_static_projection_is_deterministic_value_free_and_review_only():
    adapter = BreezyApplicationAdapter()
    markup = FIXTURE.read_bytes()

    with (
        patch("socket.create_connection", side_effect=AssertionError("network forbidden")),
        patch.object(Popen, "__init__", side_effect=AssertionError("browser forbidden")),
    ):
        report = adapter.analyze_form(markup, route_url=ROUTE)

    assert report == {
        "status": "REVIEW_REQUIRED",
        "reason": "MANUAL_REVIEW_REQUIRED",
        "fields": [
            {
                "id": "email", "name": "email", "type": "email",
                "required": True, "review_reason": "UNKNOWN_QUESTION",
            },
            {
                "id": "phone", "name": "phone", "type": "tel",
                "required": False, "review_reason": "UNKNOWN_QUESTION",
            },
        ],
    }
    assert adapter.requires_human_review(report) is True
    serialized = json.dumps(report, sort_keys=True)
    for private_text in PRIVATE_TEXTS:
        assert private_text not in serialized
    assert analyze_application_form("breezy", markup, route_url=ROUTE) == report


@pytest.mark.parametrize("field_name", ("email", "first_name", "phone"))
@pytest.mark.parametrize(
    "prompt_metadata",
    (
        {"labels": ["Why do you want to work here?"]},
        {"labels": [], "aria_label": "Why do you want to work here?"},
        {"labels": [], "placeholder": "Why do you want to work here?"},
        {"labels": ["Email address"], "aria_label": "Why do you want to work here?"},
        {"labels": ["Email address"], "placeholder": "Why do you want to work here?"},
    ),
    ids=("label", "aria-label", "placeholder", "label-conflict-aria", "label-conflict-placeholder"),
)
def test_custom_prompt_under_known_field_name_requires_human_review(
    field_name, prompt_metadata,
):
    adapter = BreezyApplicationAdapter()
    control = {
        "tag": "input",
        "name": field_name,
        "id": field_name,
        "input_type": "email" if field_name == "email" else "text",
        "labels": [],
        "aria_label": None,
        "placeholder": None,
        "nearby_text": None,
        "section_heading": None,
        "fieldset_legend": None,
        "unsafe_text_context": False,
        "options": [],
        **prompt_metadata,
    }
    analysis = adapter._sanitize_analysis_metadata(analyze_controls([control]))
    for field in analysis["fields"]:
        field["user_visible"] = True
        field["user_editable"] = True

    assert adapter.requires_human_review(analysis) is True
    assert "Why do you want to work here?" not in repr(analysis)


def test_known_contact_prompt_with_known_field_name_needs_no_extra_review():
    adapter = BreezyApplicationAdapter()
    analysis = adapter._sanitize_analysis_metadata(analyze_controls([{
        "tag": "input",
        "name": "email",
        "id": "email",
        "input_type": "email",
        "labels": ["Email address"],
        "aria_label": None,
        "placeholder": None,
        "nearby_text": None,
        "section_heading": None,
        "fieldset_legend": None,
        "unsafe_text_context": False,
        "options": [],
    }]))
    for field in analysis["fields"]:
        field["user_visible"] = True
        field["user_editable"] = True

    assert adapter.requires_human_review(analysis) is False
