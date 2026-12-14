"""Workable detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

WORKABLE_ADAPTER = ProviderDetectionAdapter(
    provider_id="workable",
    host_suffixes=("workable.com",),
    url_patterns=(
        ("SCRIPT_URL", r"(?:apply|jobs)\.workable\.com"),
        ("PUBLIC_API", r"workable\.com/api/(?:jobs|widget)"),
    ),
    html_signature_tokens=frozenset({"workable-jobs"}),
    configuration_aliases=frozenset({"workable"}),
    detection_evidence=frozenset({
        "HOSTNAME",
        "REDIRECT_HOSTNAME",
        "SCRIPT_URL",
        "FORM_ACTION",
        "PUBLIC_API",
        "HTML_SIGNATURE",
        "EMBEDDED_CONFIGURATION",
        "STRUCTURED_METADATA",
        "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
