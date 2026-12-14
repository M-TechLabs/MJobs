"""Lever detection support; this does not enable application."""

from dataclasses import dataclass


@dataclass(frozen=True)
class LeverDetectionAdapter:
    """Evidence signatures consumed by the shared, non-fetching ATS detector."""

    provider_id: str
    host_suffixes: tuple[str, ...]
    url_patterns: tuple[tuple[str, str], ...]
    html_signature_tokens: frozenset[str]
    configuration_aliases: frozenset[str]
    detection_evidence: frozenset[str]
    application_capabilities: frozenset[str]


LEVER_ADAPTER = LeverDetectionAdapter(
    provider_id="lever",
    host_suffixes=("lever.co",),
    url_patterns=(
        ("PUBLIC_API", r"api\.lever\.co/v0/postings"),
        ("SCRIPT_URL", r"(?:jobs|widget)\.lever\.co"),
    ),
    html_signature_tokens=frozenset({"lever-jobs-container"}),
    configuration_aliases=frozenset({"lever", "leverco"}),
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
