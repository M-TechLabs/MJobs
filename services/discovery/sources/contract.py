"""Typed provider boundary and source capability declarations."""
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class SourceCapability(StrEnum):
    DISCOVERY = "DISCOVERY"
    JOB_DETAIL = "JOB_DETAIL"
    SALARY = "SALARY"
    REMOTE_METADATA = "REMOTE_METADATA"
    APPLICATION_REDIRECT = "APPLICATION_REDIRECT"
    DIRECT_APPLICATION = "DIRECT_APPLICATION"
    APPLICATION_STATUS = "APPLICATION_STATUS"


class CollectionStrategy(StrEnum):
    API = "API"
    FEED = "FEED"
    PUBLIC_JSON = "PUBLIC_JSON"
    PUBLIC_HTML = "PUBLIC_HTML"
    BROWSER = "BROWSER"
    ACCESSIBILITY = "ACCESSIBILITY"
    ASSISTED = "ASSISTED"
    MANUAL = "MANUAL"
    DISABLED = "DISABLED"


# MJ-REQ-018 requirement ladder. Implemented automatic collection rungs have
# concrete strategies here: API (1), RSS/Atom (3), public structured JSON (4),
# structured HTML (5), browser rendering (6), and accessibility/DOM
# interpretation (7). OCR fallback (8) remains a separate unimplemented stage
# tied to issue #132 and is intentionally not mapped by this module.
REQUIREMENT_COLLECTION_PRECEDENCE = (
    "DOCUMENTED_OFFICIAL_API",
    "DOCUMENTED_PUBLIC_FEED",
    "RSS_ATOM",
    "PUBLIC_STRUCTURED_JSON",
    "STRUCTURED_HTML",
    "BROWSER_RENDERING",
    "ACCESSIBILITY_DOM",
    "OCR_FALLBACK",
)
_STRATEGY_PRECEDENCE = {
    CollectionStrategy.API: "DOCUMENTED_OFFICIAL_API",
    CollectionStrategy.FEED: "RSS_ATOM",
    CollectionStrategy.PUBLIC_JSON: "PUBLIC_STRUCTURED_JSON",
    CollectionStrategy.PUBLIC_HTML: "STRUCTURED_HTML",
    CollectionStrategy.BROWSER: "BROWSER_RENDERING",
    CollectionStrategy.ACCESSIBILITY: "ACCESSIBILITY_DOM",
}


def collection_precedence_tier(strategy) -> str | None:
    """Return the implemented requirement-ladder rung for one strategy."""
    if not isinstance(strategy, CollectionStrategy):
        try:
            strategy = CollectionStrategy(strategy)
        except (TypeError, ValueError):
            return None
    return _STRATEGY_PRECEDENCE.get(strategy)


def collection_precedence_order(tier) -> int | None:
    """Return the 1-based requirement-ladder position for a known tier."""
    try:
        return REQUIREMENT_COLLECTION_PRECEDENCE.index(tier) + 1
    except ValueError:
        return None


class LocaleCapabilityState(StrEnum):
    """Coverage of one locale fact; absence of a declaration remains unknown."""

    SUPPORTED = "SUPPORTED"
    PARTIAL = "PARTIAL"
    UNSUPPORTED = "UNSUPPORTED"


@dataclass(frozen=True)
class SourceLocaleCapabilities:
    """Bounded provider-level locale coverage, separate from per-job facts."""

    country: LocaleCapabilityState
    currency: LocaleCapabilityState
    remote: LocaleCapabilityState

    def as_dict(self) -> dict[str, object]:
        return {
            "version": 1,
            "country": self.country.value,
            "currency": self.currency.value,
            "remote": self.remote.value,
        }


@dataclass(frozen=True)
class SourceCapabilities:
    strategy: CollectionStrategy
    features: frozenset[SourceCapability]
    locale_metadata: SourceLocaleCapabilities | None = None

    def supports(self, capability: SourceCapability) -> bool:
        return capability in self.features

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "strategy": self.strategy.value,
            "capabilities": sorted(capability.value for capability in self.features),
        }
        payload.update({
            capability.value.casefold(): capability in self.features
            for capability in SourceCapability
        })
        # Older adapters deliberately omit this object. Missing means
        # UNDECLARED, never UNSUPPORTED; locale metadata is opt-in so existing
        # capability payload keys and ordinary adapters remain unchanged.
        if self.locale_metadata is not None:
            payload["locale_metadata"] = self.locale_metadata.as_dict()
        return payload


@dataclass(frozen=True)
class SourceCompany:
    identity_parts: tuple[str, ...]
    name: str
    domain: str


@dataclass(frozen=True)
class SourceItem:
    raw: dict
    company: SourceCompany


@dataclass(frozen=True)
class SearchBatch:
    endpoint: str
    items: tuple[SourceItem, ...]
    source_company: SourceCompany | None = None
    complete_inventory: bool = False


@dataclass(frozen=True)
class QuarantinedSearchBatch(SearchBatch):
    """Search results with distinct provider identities excluded for conflicts."""

    quarantined_id_count: int = 0


class SourceAdapter(Protocol):
    def search(self) -> SearchBatch: ...
    def fetch(self, job_id: int) -> dict: ...
    def normalize(self, raw: dict) -> dict: ...
    def health(self) -> str: ...
    def capabilities(self) -> SourceCapabilities: ...
