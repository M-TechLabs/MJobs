"""Provider-neutral, opt-in search results for employer career discovery.

Search output is untrusted candidate data. Callers must still validate any URL
through the bounded company-discovery transport before making a request.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Protocol
from urllib.parse import urlsplit


@dataclass(frozen=True)
class CompanySearchCandidate:
    url: str
    title: str
    snippet: str
    provider: str
    query: str
    evidence: tuple[str, ...] = ("SEARCH_PROVIDER_RESULT",)


class WebDiscoveryProvider(Protocol):
    """Small adapter contract; API vendors and custom endpoints implement it."""

    provider_id: str

    def search(self, query: str, *, limit: int) -> Iterable[Mapping[str, object]]: ...


class DisabledWebDiscoveryProvider:
    """Default provider. Existing supplied-site discovery works without search."""

    provider_id = "disabled"

    def search(self, query: str, *, limit: int) -> tuple[()]:
        return ()


_OPAQUE_PROVIDER_ID = re.compile(r"^[0-9a-f]{32}$")
_CONFIG_REVISION = re.compile(r"^[0-9a-f]{64}$")
_APPROVAL_FIELDS = frozenset({
    "schema_version", "approved", "profile_id", "profile_version",
    "provider_id", "config_revision",
})


@dataclass(frozen=True)
class WebDiscoveryProviderConfig:
    """The only current config knob is the existing bounded search result limit."""

    result_limit: int = 5

    def __post_init__(self) -> None:
        if type(self.result_limit) is not int or not 1 <= self.result_limit <= 20:
            raise ValueError("COMPANY_SEARCH_CONFIG_INVALID")


def web_discovery_config_revision(config: WebDiscoveryProviderConfig) -> str:
    """Bind approvals to the supported, non-secret scalar configuration."""
    if type(config) is not WebDiscoveryProviderConfig:
        raise ValueError("COMPANY_SEARCH_CONFIG_INVALID")
    if type(config.result_limit) is not int or not 1 <= config.result_limit <= 20:
        raise ValueError("COMPANY_SEARCH_CONFIG_INVALID")
    semantic_config = f"company-web-discovery-config-v1\nresult_limit={config.result_limit}\n"
    return hashlib.sha256(semantic_config.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class WebDiscoveryProviderRegistration:
    """Server-owned synthetic factory registration; never populated from a request."""

    opaque_id: str
    config: WebDiscoveryProviderConfig
    factory: Callable[[WebDiscoveryProviderConfig], WebDiscoveryProvider]
    config_revision: str = field(init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.opaque_id, str) or not _OPAQUE_PROVIDER_ID.fullmatch(self.opaque_id):
            raise ValueError("COMPANY_SEARCH_PROVIDER_ID_INVALID")
        if not callable(self.factory):
            raise ValueError("COMPANY_SEARCH_FACTORY_INVALID")
        if type(self.config) is not WebDiscoveryProviderConfig:
            raise ValueError("COMPANY_SEARCH_CONFIG_INVALID")
        revision = web_discovery_config_revision(self.config)
        object.__setattr__(self, "config_revision", revision)


class WebDiscoveryProviderRegistry:
    """Server-only allowlist. Empty by default; profiles can only reference its opaque IDs."""

    def __init__(self, registrations: Iterable[WebDiscoveryProviderRegistration] = ()) -> None:
        self._registrations = tuple(registrations)

    def provider_for_approval(self, current_profile: Mapping[str, object],
                              approval: object) -> WebDiscoveryProvider:
        """Return a provider only for one exact current profile and registry revision."""
        if not isinstance(current_profile, Mapping) or not isinstance(approval, Mapping):
            return DisabledWebDiscoveryProvider()
        profile_id = current_profile.get("id")
        profile_version = current_profile.get("version")
        if (not isinstance(profile_id, str) or not profile_id
                or not isinstance(profile_version, str) or not profile_version):
            return DisabledWebDiscoveryProvider()
        if (set(approval) != _APPROVAL_FIELDS
                or type(approval.get("schema_version")) is not int
                or approval.get("schema_version") != 1
                or approval.get("approved") is not True
                or approval.get("profile_id") != profile_id
                or approval.get("profile_version") != profile_version):
            return DisabledWebDiscoveryProvider()
        opaque_id = approval.get("provider_id")
        revision = approval.get("config_revision")
        if (not isinstance(opaque_id, str) or not _OPAQUE_PROVIDER_ID.fullmatch(opaque_id)
                or not isinstance(revision, str) or not _CONFIG_REVISION.fullmatch(revision)):
            return DisabledWebDiscoveryProvider()
        matches = [item for item in self._registrations
                   if isinstance(item, WebDiscoveryProviderRegistration)
                   and item.opaque_id == opaque_id]
        if len(matches) != 1 or matches[0].config_revision != revision:
            return DisabledWebDiscoveryProvider()
        registration = matches[0]
        try:
            provider = registration.factory(registration.config)
        except Exception:
            return DisabledWebDiscoveryProvider()
        if (provider is None or getattr(provider, "provider_id", None) != registration.opaque_id
                or not callable(getattr(provider, "search", None))):
            return DisabledWebDiscoveryProvider()
        return provider


DEFAULT_WEB_DISCOVERY_PROVIDER_REGISTRY = WebDiscoveryProviderRegistry()


def resolve_search_provider_for_profile(
        current_profile: Mapping[str, object], intent: object,
        registry: WebDiscoveryProviderRegistry | None = None) -> WebDiscoveryProvider:
    """Admission step: bind persisted non-secret intent to the trusted current profile.

    ``current_profile`` must come from persistence (id and version), never from a request.
    ``intent`` is the persisted ``CompanySearchApprovalIntent`` (model or mapping). Anything
    not exactly APPROVED, or any registry mismatch, yields the disabled provider.
    """
    if hasattr(intent, "model_dump"):
        intent = intent.model_dump()
    if not isinstance(current_profile, Mapping) or not isinstance(intent, Mapping):
        return DisabledWebDiscoveryProvider()
    if intent.get("status") != "APPROVED" or intent.get("schema_version") != 1:
        return DisabledWebDiscoveryProvider()
    approval = {
        "schema_version": 1,
        "approved": True,
        "profile_id": current_profile.get("id"),
        "profile_version": current_profile.get("version"),
        "provider_id": intent.get("provider_id"),
        "config_revision": intent.get("config_revision"),
    }
    active = DEFAULT_WEB_DISCOVERY_PROVIDER_REGISTRY if registry is None else registry
    return active.provider_for_approval(current_profile, approval)


def _candidate_url(value: object) -> str | None:
    raw = str(value or "").strip()
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return None
        _ = parsed.port
    except (TypeError, ValueError):
        return None
    return raw


def search_company_careers(company_name: str, provider: WebDiscoveryProvider | None = None,
                           *, limit: int = 5) -> tuple[CompanySearchCandidate, ...]:
    """Return bounded, provenance-tagged candidates from an optional provider."""
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("COMPANY_SEARCH_LIMIT_INVALID")
    name = " ".join(str(company_name or "").split())[:200]
    if not name:
        return ()
    selected = provider or DisabledWebDiscoveryProvider()
    search = getattr(selected, "search", None)
    provider_id = str(getattr(selected, "provider_id", "")).strip()
    if not callable(search) or not provider_id:
        raise ValueError("COMPANY_SEARCH_PROVIDER_INVALID")
    query = f"{name} careers jobs"
    raw_results = search(query, limit=limit)
    if raw_results is None or isinstance(raw_results, (str, bytes, Mapping)):
        raise ValueError("COMPANY_SEARCH_RESPONSE_INVALID")
    results = []
    for position, item in enumerate(raw_results):
        if position >= 100:
            break
        if not isinstance(item, Mapping):
            continue
        url = _candidate_url(item.get("url"))
        if not url:
            continue
        results.append(CompanySearchCandidate(
            url=url,
            title=str(item.get("title") or "")[:300],
            snippet=str(item.get("snippet") or "")[:1000],
            provider=provider_id,
            query=query,
        ))
        if len(results) == limit:
            break
    return tuple(results)
