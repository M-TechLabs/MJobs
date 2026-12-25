"""Immutable selection of explicitly supported read-only source adapters."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from importlib import import_module
import os
import re
from types import MappingProxyType

from services.company_discovery.aggregator_assessment import (
    ASSESSED_AGGREGATOR_PROVIDER_IDS,
)
from services.discovery.sources.contract import SourceAdapter
from services.discovery.sources.greenhouse import SourceError


_ID = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_MODULE_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
# HiringCafe's assessment is blocked (docs/sources/HIRINGCAFE.md), so a
# deployment extension must not register it either.
_RESERVED = frozenset({"disabled", "hiringcafe", "hiring_cafe"})


def _factory(module_name, type_name, *, default_tenant=False, default_rate_limit=60):
    def create(source, *, transport=None, check=None):
        adapter_type = getattr(import_module(module_name), type_name)
        tenant = source.get("tenant", "default") if default_tenant else source["tenant"]
        return adapter_type(
            tenant, transport=transport, check=check,
            request_timeout=source.get("request_timeout", 10),
            rate_limit=source.get("rate_limit", default_rate_limit),
            concurrency=source.get("concurrency", 1),
        )
    return create


def _browser_factory(source, *, transport=None, check=None):
    # Browser origins are selected only by trusted worker configuration, never
    # by operation parameters. BrowserCollection rejects an absent configuration.
    if transport is not None:
        raise SourceError("SOURCE_TRANSPORT_UNSUPPORTED")
    from services.discovery.sources.browser import BrowserCollection
    return BrowserCollection(
        source.get("tenant"), check=check,
        request_timeout=source.get("request_timeout", 10),
        rate_limit=source.get("rate_limit", 60),
    )


def _accessibility_factory(source, *, transport=None, check=None):
    # The DOM/accessibility stage shares the browser collector's trusted-origin
    # configuration and bounded runtime; callers still cannot select a URL.
    if transport is not None:
        raise SourceError("SOURCE_TRANSPORT_UNSUPPORTED")
    from services.discovery.sources.accessibility_dom import AccessibilityDomCollection
    return AccessibilityDomCollection(
        source.get("tenant"), check=check,
        request_timeout=source.get("request_timeout", 10),
        rate_limit=source.get("rate_limit", 60),
    )


def _remote_rocketship_factory(source, *, transport=None, check=None):
    # The only permitted mode is an explicit no-key sandbox preview. Live access
    # is paid/authenticated and is intentionally not implemented here.
    from services.discovery.sources.remoterocketship import RemoteRocketshipSandbox
    return RemoteRocketshipSandbox(
        source.get("tenant", "default"), transport=transport, check=check,
        request_timeout=source.get("request_timeout", 10),
        rate_limit=source.get("rate_limit", 60),
        concurrency=source.get("concurrency", 1),
        sandbox_preview=source.get("sandbox_preview", False),
        api_key=source.get("api_key"),
    )


_BUILTINS = (
    ("lever", _factory("services.discovery.sources.lever", "Lever")),
    ("greenhouse", _factory("services.discovery.sources.greenhouse", "Greenhouse")),
    ("recruitee", _factory("services.discovery.sources.recruitee", "Recruitee")),
    ("workable", _factory("services.discovery.sources.workable", "Workable")),
    ("ashby", _factory("services.discovery.sources.ashby", "Ashby")),
    ("smartrecruiters", _factory("services.discovery.sources.smartrecruiters", "SmartRecruiters")),
    ("testedrecruits", _factory("services.discovery.sources.testedrecruits", "TestedRecruits")),
    ("remotive", _factory("services.discovery.sources.remotive", "Remotive", default_tenant=True)),
    ("wwr", _factory("services.discovery.sources.wwr", "WeWorkRemotely", default_tenant=True)),
    ("yubhub", _factory("services.discovery.sources.yubhub", "YubHub", default_tenant=True, default_rate_limit=30)),
    ("remoteok", _factory("services.discovery.sources.remoteok", "RemoteOK", default_tenant=True)),
    ("arbeitnow", _factory("services.discovery.sources.arbeitnow", "Arbeitnow", default_tenant=True)),
    ("usajobs", _factory("services.discovery.sources.usajobs", "USAJobs", default_tenant=True)),
    ("remoterocketship", _remote_rocketship_factory),
    ("browser", _browser_factory),
    ("accessibility", _accessibility_factory),
)


def _source_id(value):
    if not isinstance(value, str) or not value.isascii() or not _ID.fullmatch(value):
        return None
    return "remoteok" if value == "remote_ok" else value


class SourceAdapterRegistry:
    """An immutable per-runtime snapshot of built-in and extension factories."""

    def __init__(self, extensions: Iterable[tuple[str, object]] = (), *, disabled=()):
        factories = dict(_BUILTINS)
        extension_ids = set()
        for entry in tuple(extensions):
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise ValueError("SOURCE_ADAPTER_DECLARATION_INVALID")
            provider, factory = entry
            provider_id = _source_id(provider)
            if provider_id is None or provider != provider_id or not callable(factory):
                raise ValueError("SOURCE_ADAPTER_DECLARATION_INVALID")
            if provider_id in extension_ids:
                raise ValueError("SOURCE_ADAPTER_ID_DUPLICATE")
            if (provider_id in ASSESSED_AGGREGATOR_PROVIDER_IDS
                    or provider_id in factories or provider_id in _RESERVED):
                raise ValueError("SOURCE_ADAPTER_ID_RESERVED")
            extension_ids.add(provider_id)
            factories[provider_id] = factory

        disabled_ids = set()
        for provider in tuple(disabled):
            provider_id = _source_id(provider)
            if provider_id is None or provider != provider_id:
                raise ValueError("SOURCE_ADAPTER_ID_INVALID")
            if provider_id in ASSESSED_AGGREGATOR_PROVIDER_IDS:
                raise ValueError("SOURCE_ADAPTER_ID_RESERVED")
            if provider_id not in factories:
                raise ValueError("SOURCE_ADAPTER_ID_UNKNOWN")
            disabled_ids.add(provider_id)
        self._factories = MappingProxyType(factories)
        self._disabled = frozenset(disabled_ids)

    @property
    def factories(self):
        return self._factories

    def providers(self) -> tuple[str, ...]:
        return tuple(provider for provider in self._factories if provider not in self._disabled)

    def create(self, source: object, *, transport=None, check=None) -> SourceAdapter:
        if not isinstance(source, Mapping):
            raise SourceError("SOURCE_UNSUPPORTED")
        provider_id = _source_id(source.get("provider"))
        if (provider_id is None or provider_id in ASSESSED_AGGREGATOR_PROVIDER_IDS
                or provider_id in self._disabled):
            raise SourceError("SOURCE_UNSUPPORTED")
        factory = self._factories.get(provider_id)
        if factory is None:
            raise SourceError("SOURCE_UNSUPPORTED")
        try:
            return factory(source, transport=transport, check=check)
        except ImportError:
            raise SourceError("SOURCE_UNSUPPORTED") from None


DEFAULT_SOURCE_ADAPTER_REGISTRY = SourceAdapterRegistry()


def configured_extension_registry_module(module_name: str | None = None) -> str:
    """Return the trusted deployment selector in a queue-safe form."""
    if module_name is None:
        module_name = os.environ.get("MJOBS_EXTENSION_REGISTRY_MODULE", "").strip()
    if not isinstance(module_name, str):
        raise ValueError("SOURCE_ADAPTER_CONFIGURATION_INVALID")
    if not module_name:
        return ""
    if (len(module_name) > 255 or not module_name.isascii()
            or not _MODULE_ID.fullmatch(module_name)):
        raise ValueError("SOURCE_ADAPTER_CONFIGURATION_INVALID")
    return module_name


def configured_source_registry(module_name: str | None = None) -> SourceAdapterRegistry:
    """Load the immutable deployment registry selected for this process."""
    module_name = configured_extension_registry_module(module_name)
    if not module_name:
        return DEFAULT_SOURCE_ADAPTER_REGISTRY
    try:
        registry = getattr(import_module(module_name), "SOURCE_ADAPTER_REGISTRY")
    except (ImportError, AttributeError):
        raise ValueError("SOURCE_ADAPTER_CONFIGURATION_INVALID") from None
    if not isinstance(registry, SourceAdapterRegistry):
        raise ValueError("SOURCE_ADAPTER_CONFIGURATION_INVALID")
    return registry


def source_adapter(source: dict, *, transport=None, check=None,
                   registry: SourceAdapterRegistry | None = None) -> SourceAdapter:
    selected = DEFAULT_SOURCE_ADAPTER_REGISTRY if registry is None else registry
    if not isinstance(selected, SourceAdapterRegistry):
        raise SourceError("SOURCE_UNSUPPORTED")
    return selected.create(source, transport=transport, check=check)
