"""BambooHR detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

BAMBOOHR_ADAPTER = ProviderDetectionAdapter(
    provider_id="bamboohr",
    host_suffixes=("bamboohr.com",),
    url_patterns=(("URL_STRUCTURE", r"/careers/list(?:\.php)?|/jobs/view\.php"),),
    html_signature_tokens=frozenset({"bamboohr-careers", "bamboohr-job-board"}),
    configuration_aliases=frozenset({"bamboohr"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
