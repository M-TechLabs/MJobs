"""Explicit provider-level locale coverage declarations.

Each entry states what one adapter can truthfully project about a job's
country, currency, and remote-region scope. A provider without an entry is
UNDECLARED: MJobs neither claims support nor infers that it is unsupported.
Declarations describe provider capability, never a specific job's facts and
never a country/currency by inference from unrelated text.
"""
from dataclasses import dataclass
from types import MappingProxyType

from services.discovery.search_semantics import US_STATES
from services.discovery.sources.contract import (
    LocaleCapabilityState, SourceLocaleCapabilities,
)


# Arbeitnow exposes a free-text location and a remote boolean. Only recognized
# explicit location facts are projected; it has no salary field and does not
# infer a currency.
ARBEITNOW_LOCALE = SourceLocaleCapabilities(
    country=LocaleCapabilityState.PARTIAL,
    currency=LocaleCapabilityState.UNSUPPORTED,
    remote=LocaleCapabilityState.PARTIAL,
)

# Remote OK carries a structured location string and structured salary. Only
# exact recognized restriction values and explicit U.S.-dollar amounts are
# projected; everything else stays unknown.
REMOTEOK_LOCALE = SourceLocaleCapabilities(
    country=LocaleCapabilityState.PARTIAL,
    currency=LocaleCapabilityState.PARTIAL,
    remote=LocaleCapabilityState.PARTIAL,
)

# We Work Remotely publishes explicit region/country fields and an optional
# salary description. Only recognized country values and explicit U.S.-dollar
# amounts are projected; empty, conflicting, or unrecognized values stay
# unknown.
WWR_LOCALE = SourceLocaleCapabilities(
    country=LocaleCapabilityState.PARTIAL,
    currency=LocaleCapabilityState.PARTIAL,
    remote=LocaleCapabilityState.PARTIAL,
)

# TestedRecruits publishes a company-scoped listing with no location or salary
# fields. Its normalized rows deliberately leave country, currency, and remote
# scope unknown, so it cannot serve geography or remote-region filters.
TESTEDRECRUITS_LOCALE = SourceLocaleCapabilities(
    country=LocaleCapabilityState.UNSUPPORTED,
    currency=LocaleCapabilityState.UNSUPPORTED,
    remote=LocaleCapabilityState.UNSUPPORTED,
)


PROVIDER_LOCALE_METADATA = MappingProxyType({
    "arbeitnow": ARBEITNOW_LOCALE,
    "remoteok": REMOTEOK_LOCALE,
    "wwr": WWR_LOCALE,
    "testedrecruits": TESTEDRECRUITS_LOCALE,
})


@dataclass(frozen=True)
class LocaleFilterAllowlist:
    """Values a provider can actually emit for saved-search locale filters."""

    countries: frozenset[str]
    remote_regions: frozenset[str]


# Every PARTIAL provider in this slice normalizes only these ISO 3166-1
# alpha-2 countries from explicit structured evidence.
_SUPPORTED_COUNTRIES = frozenset({"US", "CA", "GB"})
_WORLDWIDE = frozenset({"WORLDWIDE"})

# Arbeitnow delegates to classify_location, which emits US state postal codes
# for restricted state lists plus US/CA/GB and WORLDWIDE.
_ARBEITNOW_REGIONS = _SUPPORTED_COUNTRIES | _WORLDWIDE | US_STATES

# Remote OK emits US/CA/GB and WORLDWIDE plus US state tokens. It spells the
# ambiguous California state as "California" (CA always means Canada here) and
# only emits other postal codes as state codes.
_REMOTEOK_REGIONS = (
    _SUPPORTED_COUNTRIES | _WORLDWIDE | (US_STATES - {"CA"})
    | frozenset({"California"})
)

# We Work Remotely emits country-level regions only; an explicit state scope is
# kept in the separate state field and produces no remote-region token.
_WWR_REGIONS = _SUPPORTED_COUNTRIES | _WORLDWIDE

PROVIDER_LOCALE_FILTER_ALLOWLISTS = MappingProxyType({
    "arbeitnow": LocaleFilterAllowlist(_SUPPORTED_COUNTRIES, _ARBEITNOW_REGIONS),
    "remoteok": LocaleFilterAllowlist(_SUPPORTED_COUNTRIES, _REMOTEOK_REGIONS),
    "wwr": LocaleFilterAllowlist(_SUPPORTED_COUNTRIES, _WWR_REGIONS),
})


def declared_locale_metadata(provider):
    """Return the reviewed declaration for one provider, or None if undeclared."""
    return PROVIDER_LOCALE_METADATA.get(provider) if isinstance(provider, str) else None


def declared_locale_filter_allowlist(provider):
    """Return the emittable filter values for a PARTIAL provider, or None."""
    return (
        PROVIDER_LOCALE_FILTER_ALLOWLISTS.get(provider)
        if isinstance(provider, str) else None
    )
