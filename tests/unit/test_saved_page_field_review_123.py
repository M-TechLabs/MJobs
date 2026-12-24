"""MJ-REQ-122: advertised saved-page field review matches what dispatch does."""
from __future__ import annotations

import pytest

from services.applications.form_review_providers import (
    analyze_application_form,
    saved_page_field_review,
)
from services.applications.provider_registry import (
    ApplicationAdapterRegistry,
    providers,
)
from tests.unit.test_application_adapter_contract import CANONICAL_ROUTES

FORM = (
    '<form><input id="email" name="email" type="email" aria-label="Email" '
    'autocomplete="email" required></form>'
)


@pytest.mark.parametrize("provider", providers())
def test_advertised_field_review_matches_dispatch(provider):
    report = analyze_application_form(
        provider, FORM, route_url=CANONICAL_ROUTES[provider],
    )
    assert report["reason"] not in {"ROUTE_UNSUPPORTED", "PROVIDER_UNSUPPORTED",
                                    "ANALYSIS_FAILED"}
    assert saved_page_field_review(provider) is bool(report["fields"])


def test_unknown_and_extension_providers_are_unstated():
    registry = ApplicationAdapterRegistry((("acme_ats", object),))
    assert saved_page_field_review("acme_ats", registry=registry) is None
    assert saved_page_field_review("unknown") is None
    assert saved_page_field_review(None) is None
