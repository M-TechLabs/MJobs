"""Recruitee detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

RECRUITEE_ADAPTER = ProviderDetectionAdapter(
    provider_id="recruitee",
    host_suffixes=("recruitee.com",),
    url_patterns=(("SCRIPT_URL", r"(?:jobs|careers)\.recruitee\.com"),),
    html_signature_tokens=frozenset({"recruitee-careers", "recruitee-job-board"}),
    configuration_aliases=frozenset({"recruitee"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "SCRIPT_URL", "FORM_ACTION",
        "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
