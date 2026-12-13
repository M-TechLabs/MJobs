"""Teamtailor detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

TEAMTAILOR_ADAPTER = ProviderDetectionAdapter(
    provider_id="teamtailor",
    host_suffixes=("teamtailor.com",),
    url_patterns=(("SCRIPT_URL", r"(?:career|jobs)\.teamtailor\.com"),),
    html_signature_tokens=frozenset(),
    configuration_aliases=frozenset({"teamtailor"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "SCRIPT_URL", "FORM_ACTION",
        "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
    }),
    application_capabilities=frozenset(),
)
