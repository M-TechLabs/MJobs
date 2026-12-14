"""ApplicantPro detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

APPLICANTPRO_ADAPTER = ProviderDetectionAdapter(
    provider_id="applicantpro",
    host_suffixes=("applicantpro.com",),
    url_patterns=(),
    html_signature_tokens=frozenset({"applicantpro-careers", "applicantpro-job-board"}),
    configuration_aliases=frozenset({"applicantpro"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
