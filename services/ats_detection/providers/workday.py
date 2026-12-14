"""Workday detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

WORKDAY_ADAPTER = ProviderDetectionAdapter(
    provider_id="workday",
    host_suffixes=("myworkdayjobs.com", "workdayjobs.com"),
    url_patterns=(
        ("URL_STRUCTURE", r"/wday/cxs/|/hcmui/candidateexperience|/job/[^/]+/[^/]+_r\d+"),
    ),
    html_signature_tokens=frozenset({"workday-candidate-experience", "myworkday-job-board"}),
    configuration_aliases=frozenset({"workday", "myworkdayjobs"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
