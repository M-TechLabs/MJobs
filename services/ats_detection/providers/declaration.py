"""Shared frozen declaration model for ATS detection-only provider modules."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderDetectionAdapter:
    """Evidence signatures consumed by the shared, non-fetching ATS detector."""

    provider_id: str
    host_suffixes: tuple[str, ...]
    url_patterns: tuple[tuple[str, str], ...]
    html_signature_tokens: frozenset[str]
    configuration_aliases: frozenset[str]
    detection_evidence: frozenset[str]
    application_capabilities: frozenset[str]
