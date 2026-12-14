"""Explicit provider-level locale coverage declarations.

Each entry states what one adapter can truthfully project about a job's
country, currency, and remote-region scope. A provider without an entry is
UNDECLARED: MJobs neither claims support nor infers that it is unsupported.
Declarations describe provider capability, never a specific job's facts and
never a country/currency by inference from unrelated text.
"""
from types import MappingProxyType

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


def declared_locale_metadata(provider):
    """Return the reviewed declaration for one provider, or None if undeclared."""
    return PROVIDER_LOCALE_METADATA.get(provider) if isinstance(provider, str) else None
