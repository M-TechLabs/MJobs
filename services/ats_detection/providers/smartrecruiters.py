"""SmartRecruiters detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

SMARTRECRUITERS_ADAPTER = ProviderDetectionAdapter(
    provider_id="smartrecruiters",
    host_suffixes=("smartrecruiters.com",),
    url_patterns=(
        ("PUBLIC_API", r"api\.smartrecruiters\.com"),
    ),
    html_signature_tokens=frozenset({"smartrecruiters-jobs"}),
    configuration_aliases=frozenset({"smartrecruiters"}),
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
