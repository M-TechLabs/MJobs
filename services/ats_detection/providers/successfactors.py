"""SAP SuccessFactors detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

SUCCESSFACTORS_ADAPTER = ProviderDetectionAdapter(
    provider_id="successfactors",
    host_suffixes=("successfactors.com", "successfactors.eu", "successfactors.de"),
    url_patterns=(("URL_STRUCTURE", r"/career\?company=|/careersection/"),),
    html_signature_tokens=frozenset({"successfactors-careers", "successfactors-job-board"}),
    configuration_aliases=frozenset({"successfactors"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
