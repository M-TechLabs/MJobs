"""JazzHR detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

JAZZHR_ADAPTER = ProviderDetectionAdapter(
    provider_id="jazzhr",
    host_suffixes=("jazz.co", "jazzhr.com", "applytojob.com"),
    url_patterns=(("URL_STRUCTURE", r"/careers/[^/]+/jobs/"),),
    html_signature_tokens=frozenset({"jazzhr-careers", "jazzhr-job-board"}),
    configuration_aliases=frozenset({"jazzhr", "jazz"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
