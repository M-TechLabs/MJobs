"""Ashby detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

ASHBY_ADAPTER = ProviderDetectionAdapter(
    provider_id="ashby",
    host_suffixes=("ashbyhq.com",),
    url_patterns=(
        ("SCRIPT_URL", r"jobs\.ashbyhq\.com|ashbyhq\.com"),
    ),
    html_signature_tokens=frozenset({"ashby-job-board"}),
    configuration_aliases=frozenset({"ashby", "ashbyhq"}),
    detection_evidence=frozenset({
        "HOSTNAME",
        "REDIRECT_HOSTNAME",
        "SCRIPT_URL",
        "FORM_ACTION",
        "HTML_SIGNATURE",
        "EMBEDDED_CONFIGURATION",
        "STRUCTURED_METADATA",
        "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
