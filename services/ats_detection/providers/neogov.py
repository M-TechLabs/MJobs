"""NEOGOV / GovernmentJobs detection support; this does not enable application."""

from dataclasses import dataclass


@dataclass(frozen=True)
class NeogovDetectionAdapter:
    """Evidence signatures consumed by the shared, non-fetching ATS detector."""

    provider_id: str
    host_suffixes: tuple[str, ...]
    url_patterns: tuple[tuple[str, str], ...]
    html_signature_tokens: frozenset[str]
    configuration_aliases: frozenset[str]
    detection_evidence: frozenset[str]
    application_capabilities: frozenset[str]


NEOGOV_ADAPTER = NeogovDetectionAdapter(
    provider_id="neogov",
    host_suffixes=("governmentjobs.com", "neogov.com"),
    url_patterns=(("URL_STRUCTURE", r"/careerpages/"),),
    html_signature_tokens=frozenset({"neogov-careers", "governmentjobs-careers"}),
    configuration_aliases=frozenset({"neogov", "governmentjobs"}),
    detection_evidence=frozenset({
        "HOSTNAME",
        "REDIRECT_HOSTNAME",
        "URL_STRUCTURE",
        "SCRIPT_URL",
        "FORM_ACTION",
        "EMBEDDED_CONFIGURATION",
        "STRUCTURED_METADATA",
        "HTML_SIGNATURE",
        "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
