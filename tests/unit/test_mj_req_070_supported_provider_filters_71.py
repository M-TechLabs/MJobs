"""MJ-REQ-070 (#71): supported vendor provider values for saved Jobs filters."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from services.discovery.jobs_query_policy import JobsMembershipQuery, resolve_jobs_membership
from services.discovery.search_profiles import _clean_job_filters


SUPPORTED_PROVIDERS = (
    "mock-ats",
    "greenhouse",
    "lever",
    "recruitee",
    "workable",
    "smartrecruiters",
)


@pytest.mark.parametrize("provider", SUPPORTED_PROVIDERS)
def test_saved_job_filters_and_jobs_query_accept_supported_vendor_providers(provider):
    cleaned = _clean_job_filters({
        "q": "",
        "remote_type": "",
        "provider": provider,
        "ats_provider": provider,
        "sort": "title",
    })
    assert cleaned["provider"] == provider
    assert cleaned["ats_provider"] == provider

    query = JobsMembershipQuery(provider=provider, ats_provider=provider)
    assert query.provider == provider
    assert query.ats_provider == provider


@pytest.mark.parametrize("provider", ["workday", "ashby", "jobvite", "unknown"])
def test_unsupported_vendor_provider_values_remain_rejected(provider):
    with pytest.raises(ValueError, match="Saved Jobs provider is invalid"):
        _clean_job_filters({
            "q": "",
            "remote_type": "",
            "provider": provider,
            "sort": "title",
        })
    with pytest.raises(ValidationError):
        JobsMembershipQuery(provider=provider)
    with pytest.raises(ValidationError):
        JobsMembershipQuery(ats_provider=provider)


def test_saved_smartrecruiters_filters_and_explicit_override_are_applied():
    criteria = {
        "job_filters": {
            "q": "",
            "remote_type": "",
            "provider": "smartrecruiters",
            "ats_provider": "smartrecruiters",
            "sort": "title",
        },
    }
    saved = resolve_jobs_membership(None, None, criteria, JobsMembershipQuery())
    assert saved["provider"] == "smartrecruiters"
    assert saved["ats_provider"] == "smartrecruiters"

    overridden = resolve_jobs_membership(
        None, None, criteria, JobsMembershipQuery(provider="greenhouse"),
    )
    assert overridden["provider"] == "greenhouse"
    assert overridden["ats_provider"] == "smartrecruiters"
