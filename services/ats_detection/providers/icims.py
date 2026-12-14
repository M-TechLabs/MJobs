"""iCIMS detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

ICIMS_ADAPTER = ProviderDetectionAdapter(
    provider_id="icims",
    host_suffixes=("icims.com",),
    url_patterns=(
        ("URL_STRUCTURE", r"/jobs/\d+/(?:job|.*?jobid=)|[?&]jobid=\d+"),
        ("SCRIPT_URL", r"(?:static|careers-[a-z0-9-]+)\.icims\.com"),
    ),
    html_signature_tokens=frozenset({"icims-careers", "icims-job-board"}),
    configuration_aliases=frozenset({"icims"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
