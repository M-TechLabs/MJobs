"""ADP Recruiting detection support; this does not enable application."""

from services.ats_detection.providers.declaration import ProviderDetectionAdapter

ADP_RECRUITING_ADAPTER = ProviderDetectionAdapter(
    provider_id="adp_recruiting",
    host_suffixes=(
        "jobs.adp.com",
        "recruiting.adp.com",
        "workforcenow.adp.com",
        "myjobs.adp.com",
        "myjobs.cf.adp.com",
    ),
    url_patterns=((
        "URL_STRUCTURE",
        r"/careers/(?:detail|job)/|/en/jobs/\d+|/mascsr/default/mdf/recruitment/recruitment\.html",
    ),),
    html_signature_tokens=frozenset({"adp-recruiting-careers", "adp-job-board"}),
    configuration_aliases=frozenset({
        "adp",
        "adprecruiting",
        "adprecruitingmanagement",
        "adpworkforcenow",
        "workforcenow",
    }),
    detection_evidence=frozenset({
        "HOSTNAME", "REDIRECT_HOSTNAME", "URL_STRUCTURE", "SCRIPT_URL",
        "FORM_ACTION", "EMBEDDED_CONFIGURATION", "STRUCTURED_METADATA",
        "HTML_SIGNATURE", "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
