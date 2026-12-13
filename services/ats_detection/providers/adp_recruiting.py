"""ADP Recruiting detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

ADP_RECRUITING_ADAPTER = ProviderDetectionAdapter(
    provider_id="adp_recruiting",
    host_suffixes=("jobs.adp.com", "recruiting.adp.com"),
    url_patterns=(("URL_STRUCTURE", r"/careers/(?:detail|job)/"),),
    html_signature_tokens=frozenset(),
    configuration_aliases=frozenset({"adp", "adprecruiting"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
    }),
    application_capabilities=frozenset(),
)
