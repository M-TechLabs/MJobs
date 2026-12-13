"""Paycom detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

PAYCOM_ADAPTER = ProviderDetectionAdapter(
    provider_id="paycom",
    host_suffixes=("paycomonline.net",),
    url_patterns=(("URL_STRUCTURE", r"/v4/ats/web.php/jobs/"),),
    html_signature_tokens=frozenset(),
    configuration_aliases=frozenset({"paycom"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
    }),
    application_capabilities=frozenset(),
)
