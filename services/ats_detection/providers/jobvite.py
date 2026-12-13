"""Jobvite detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

JOBVITE_ADAPTER = ProviderDetectionAdapter(
    provider_id="jobvite",
    host_suffixes=("jobvite.com",),
    url_patterns=(("SCRIPT_URL", r"jobs\.jobvite\.com"),),
    html_signature_tokens=frozenset(),
    configuration_aliases=frozenset({"jobvite"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "SCRIPT_URL", "FORM_ACTION",
        "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
    }),
    application_capabilities=frozenset(),
)
