"""Paylocity detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

PAYLOCITY_ADAPTER = ProviderDetectionAdapter(
    provider_id="paylocity",
    host_suffixes=("paylocity.com",),
    url_patterns=(("URL_STRUCTURE", r"/recruiting/"),),
    html_signature_tokens=frozenset({"paylocity-careers", "paylocity-job-board"}),
    configuration_aliases=frozenset({"paylocity"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
