"""Oracle Taleo detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

ORACLE_TALEO_ADAPTER = ProviderDetectionAdapter(
    provider_id="oracle_taleo",
    host_suffixes=("taleo.net",),
    url_patterns=(("URL_STRUCTURE", r"/careersection/|/careersection\.ftl"),),
    html_signature_tokens=frozenset(),
    configuration_aliases=frozenset({"taleo", "oracletaleo"}),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
    }),
    application_capabilities=frozenset(),
)
