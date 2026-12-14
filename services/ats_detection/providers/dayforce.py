"""Dayforce detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

DAYFORCE_ADAPTER = ProviderDetectionAdapter(
    provider_id="dayforce",
    host_suffixes=("dayforcehcm.com", "dayforce.com"),
    url_patterns=(("URL_STRUCTURE", r"/mydayforce/"),),
    html_signature_tokens=frozenset({"dayforce-careers", "dayforce-job-board"}),
    configuration_aliases=frozenset({"dayforce"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
