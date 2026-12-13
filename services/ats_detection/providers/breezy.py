"""Breezy detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

BREEZY_ADAPTER = ProviderDetectionAdapter(
    provider_id="breezy",
    host_suffixes=("breezy.hr",),
    url_patterns=(("SCRIPT_URL", r"breezy\.hr"),),
    html_signature_tokens=frozenset(),
    configuration_aliases=frozenset({"breezy", "breezyhr"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "SCRIPT_URL", "FORM_ACTION",
        "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
    }),
    application_capabilities=frozenset(),
)
