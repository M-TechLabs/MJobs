"""Profile-scoped capture of non-secret company-search intent, and its admission.

Passive capture only: persisting intent never performs a search. A provider is
returned to a caller only when the server-owned registry contains an exact match
for the trusted current profile version; otherwise search stays disabled.
"""
from __future__ import annotations

from sqlalchemy.exc import NoResultFound

from packages.domain.profile import CompanySearchApprovalIntent
from services.company_discovery.search import (
    DisabledWebDiscoveryProvider, WebDiscoveryProvider, WebDiscoveryProviderRegistry,
    resolve_search_provider_for_profile,
)

_PROFILE_FIELDS = ("id", "name", "email", "contact", "preferences", "facts", "answers")


def read_company_search_intent(store, profile_id: str) -> dict:
    profile = store.profile(profile_id)
    discovery = (profile.get("preferences") or {}).get("company_discovery") or {}
    return {"profile_id": profile_id, "profile_version": profile["version"],
            "intent": discovery.get("company_search_approval")}


def save_company_search_intent(store, profile_id: str, intent: object,
                               expected_version: str) -> dict:
    """Persist (or clear, with ``None``) the intent; replaying an identical intent is a no-op."""
    parsed = None
    if intent is not None:
        parsed = CompanySearchApprovalIntent.model_validate(intent).model_dump()
    profile = store.profile(profile_id)
    payload = {key: profile[key] for key in _PROFILE_FIELDS if key in profile}
    payload["preferences"]["company_discovery"]["company_search_approval"] = parsed
    store.save_profile(payload, expected_version=expected_version, require_expected_version=True)
    return read_company_search_intent(store, profile_id)


def provider_for_profile(store, profile_id: str | None,
                         registry: WebDiscoveryProviderRegistry | None = None) -> WebDiscoveryProvider:
    """Production admission: trusted profile id/version come from persistence only."""
    if not profile_id:
        return DisabledWebDiscoveryProvider()
    try:
        current = read_company_search_intent(store, profile_id)
    except NoResultFound:
        return DisabledWebDiscoveryProvider()
    return resolve_search_provider_for_profile(
        {"id": profile_id, "version": current["profile_version"]}, current["intent"], registry)
