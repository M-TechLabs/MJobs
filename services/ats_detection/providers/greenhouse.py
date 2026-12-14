"""Greenhouse detection support; this does not enable application."""

from dataclasses import dataclass


@dataclass(frozen=True)
class GreenhouseDetectionAdapter:
    """Evidence signatures consumed by the shared, non-fetching ATS detector."""

    provider_id: str
    host_suffixes: tuple[str, ...]
    url_patterns: tuple[tuple[str, str], ...]
    html_signature_tokens: frozenset[str]
    configuration_aliases: frozenset[str]
    detection_evidence: frozenset[str]
    application_capabilities: frozenset[str]


GREENHOUSE_ADAPTER = GreenhouseDetectionAdapter(
    provider_id="greenhouse",
    host_suffixes=("greenhouse.io", "grnh.se"),
    url_patterns=(
        ("SCRIPT_URL", r"(?:boards|job-boards)\.greenhouse\.io/embed|grnh\.se"),
        ("PUBLIC_API", r"(?:boards|harvest)\.greenhouse\.io"),
    ),
    html_signature_tokens=frozenset({"grnhse_app", "greenhouse-job-board"}),
    configuration_aliases=frozenset({"greenhouse", "greenhouseio", "grnh"}),
    detection_evidence=frozenset({
        "HOSTNAME",
        "REDIRECT_HOSTNAME",
        "SCRIPT_URL",
        "FORM_ACTION",
        "PUBLIC_API",
        "HTML_SIGNATURE",
        "EMBEDDED_CONFIGURATION",
        "STRUCTURED_METADATA",
        "BOARD_LINK",
        "NETWORK_ENDPOINT",
    }),
    application_capabilities=frozenset(),
)
