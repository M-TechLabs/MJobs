"""Saved-search admission for provider locale filter combinations.

A saved search that names explicit sources must not silently pair a geography
filter with a provider that cannot supply that evidence: every such row would
be filtered out or misrepresented. Only reviewed declarations participate;
an UNDECLARED provider is not inferred to be unsupported.
"""
from services.discovery.sources.contract import LocaleCapabilityState
from services.discovery.sources.locale import (
    declared_locale_filter_allowlist, declared_locale_metadata,
)


class SearchLocaleAdmissionError(ValueError):
    """One selected source cannot truthfully serve the requested locale filter."""


def _requested(criteria, key):
    values = criteria.get(key)
    if not isinstance(values, list):
        return []
    unique = {}
    for value in values:
        if isinstance(value, str) and value.strip():
            unique.setdefault(value.strip().casefold(), value.strip())
    return sorted(unique.values(), key=str.casefold)


def _not_emittable(requested, allowed):
    """Return requested values the provider never emits, preserving input case."""
    folded = {value.casefold() for value in allowed}
    return [value for value in requested if value.casefold() not in folded]


def validate_search_locale_filters(criteria, sources):
    """Reject explicit saved-search source selections that cannot serve filters.

    ``sources`` are mappings with at least ``provider``. Raises
    :class:`SearchLocaleAdmissionError` naming every offending provider and the
    requested values so callers can surface an actionable 422 rather than
    returning a misleading empty result later.
    """
    countries = _requested(criteria, "countries")
    remote_regions = _requested(criteria, "remote_regions")
    if not countries and not remote_regions:
        return
    failures = []
    seen = set()
    for source in sources:
        provider = source.get("provider")
        if not isinstance(provider, str) or provider in seen:
            continue
        seen.add(provider)
        declared = declared_locale_metadata(provider)
        if declared is None:
            continue
        allowlist = declared_locale_filter_allowlist(provider)
        if countries:
            if declared.country is LocaleCapabilityState.UNSUPPORTED:
                failures.append(
                    f"provider {provider} cannot supply country metadata "
                    f"for {', '.join(countries)}")
            elif allowlist is not None:
                unsupported = _not_emittable(countries, allowlist.countries)
                if unsupported:
                    failures.append(
                        f"provider {provider} does not support requested "
                        f"country values: {', '.join(unsupported)}")
        if remote_regions:
            if declared.remote is LocaleCapabilityState.UNSUPPORTED:
                failures.append(
                    f"provider {provider} cannot supply remote-region metadata "
                    f"for {', '.join(remote_regions)}")
            elif allowlist is not None:
                unsupported = _not_emittable(
                    remote_regions, allowlist.remote_regions)
                if unsupported:
                    failures.append(
                        f"provider {provider} does not support requested "
                        f"remote-region values: {', '.join(unsupported)}")
    if failures:
        raise SearchLocaleAdmissionError(
            "Unsupported saved-search locale filter: " + "; ".join(failures))
