"""UKG / UltiPro detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

UKG_ADAPTER = ProviderDetectionAdapter(
    provider_id="ukg",
    host_suffixes=("ultipro.com", "jobs.ukg.com"),
    url_patterns=(("URL_STRUCTURE", r"/careers/job/|/careers/jobs/"),),
    html_signature_tokens=frozenset({"ukg-careers", "ultipro-job-board"}),
    configuration_aliases=frozenset({"ukg", "ultipro"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
