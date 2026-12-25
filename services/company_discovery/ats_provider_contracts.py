"""Validated contracts joining authoritative ATS evidence to public collectors.

Detection signatures remain advisory. Only providers registered here can be
enrolled as public ATS inventories, and each contract names the existing
tenant evidence, endpoint builder, parser adapter, and collector key.

The current local contract scope is Greenhouse, region-qualified Lever,
Ashby, Recruitee, SmartRecruiters and Workable board links because each has an
explicit tenant parser and bounded source adapter. This registry records code support only; it
contains no observed employer tenant or live-provider qualification.
"""
from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
import re
from types import MappingProxyType
from collections.abc import Iterable


_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_REFERENCE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*){1,8}\Z")


@dataclass(frozen=True)
class PublicATSProviderContract:
    """Explicit wiring required before a detected ATS can be publicly collected."""

    provider_id: str
    tenant_evidence: str
    endpoint_builder: str
    parser_adapter: str
    collector_key: str

    def validate(self) -> "PublicATSProviderContract":
        if (not isinstance(self.provider_id, str) or not _IDENTIFIER.fullmatch(self.provider_id)
                or not isinstance(self.collector_key, str)
                or not _IDENTIFIER.fullmatch(self.collector_key)
                or self.collector_key != self.provider_id
                or any(not isinstance(value, str) or not _REFERENCE.fullmatch(value)
                       for value in (self.tenant_evidence, self.endpoint_builder, self.parser_adapter))):
            raise ValueError("ATS_PROVIDER_CONTRACT_INVALID")
        return self

    @staticmethod
    def _resolve(reference: str):
        module_name, _, attribute = reference.rpartition(".")
        try:
            value = getattr(import_module(module_name), attribute)
        except (ImportError, AttributeError):
            raise ValueError("ATS_PROVIDER_CONTRACT_REFERENCE_INVALID") from None
        if not callable(value):
            raise ValueError("ATS_PROVIDER_CONTRACT_REFERENCE_INVALID")
        return value

    def validate_runtime(self, collector_registry) -> "PublicATSProviderContract":
        """Resolve all named code bindings and require an installed collector."""
        self.validate()
        if (collector_registry is None
                or self.collector_key not in collector_registry.providers()):
            raise ValueError("ATS_PROVIDER_CONTRACT_COLLECTOR_UNAVAILABLE")
        self._resolve(self.tenant_evidence)
        self._resolve(self.endpoint_builder)
        self._resolve(self.parser_adapter)
        return self

    def tenant_candidates(self, career_url: str, html: str) -> tuple[str, ...]:
        """Extract declared provider tenants from the supplied page evidence."""
        self.validate()
        values = self._resolve(self.tenant_evidence)(career_url, html)
        if (not isinstance(values, (set, frozenset))
                or any(not isinstance(value, str) or not value.strip() for value in values)):
            raise ValueError("ATS_PROVIDER_TENANT_EVIDENCE_INVALID")
        return tuple(sorted(value.strip() for value in values))

    def build_endpoint(self, tenant: str, collector_registry) -> str:
        self.validate_runtime(collector_registry)
        return self._resolve(self.endpoint_builder)(tenant)


class PublicATSProviderRegistry:
    """Immutable, fail-closed registry for public ATS enrollment contracts."""

    def __init__(self, contracts: Iterable[PublicATSProviderContract] = ()):
        selected = {}
        for contract in tuple(contracts):
            if not isinstance(contract, PublicATSProviderContract):
                raise ValueError("ATS_PROVIDER_CONTRACT_INVALID")
            contract.validate()
            if contract.provider_id in selected:
                raise ValueError("ATS_PROVIDER_CONTRACT_DUPLICATE")
            selected[contract.provider_id] = contract
        self._contracts = MappingProxyType(selected)

    @property
    def contracts(self):
        return self._contracts

    def get(self, provider_id: str) -> PublicATSProviderContract | None:
        return self._contracts.get(provider_id) if isinstance(provider_id, str) else None

    def validate_runtime(self, collector_registry) -> "PublicATSProviderRegistry":
        for contract in self._contracts.values():
            contract.validate_runtime(collector_registry)
        return self


PUBLIC_ATS_PROVIDER_REGISTRY = PublicATSProviderRegistry((
    PublicATSProviderContract(
        provider_id="ashby",
        tenant_evidence="services.ats_detection.board_links.ashby_board_tenants",
        endpoint_builder="services.company_discovery.ats_enrollment._ashby_endpoint",
        parser_adapter="services.discovery.sources.ashby.Ashby",
        collector_key="ashby",
    ),
    PublicATSProviderContract(
        provider_id="greenhouse",
        tenant_evidence="services.ats_detection.board_links.greenhouse_board_tenants",
        endpoint_builder="services.company_discovery.ats_enrollment._greenhouse_endpoint",
        parser_adapter="services.discovery.sources.greenhouse.Greenhouse",
        collector_key="greenhouse",
    ),
    PublicATSProviderContract(
        provider_id="lever",
        tenant_evidence="services.ats_detection.board_links.lever_board_tenants",
        endpoint_builder="services.company_discovery.ats_enrollment._lever_endpoint",
        parser_adapter="services.discovery.sources.lever.Lever",
        collector_key="lever",
    ),
    PublicATSProviderContract(
        provider_id="recruitee",
        tenant_evidence="services.ats_detection.board_links.recruitee_board_tenants",
        endpoint_builder="services.company_discovery.ats_enrollment._recruitee_endpoint",
        parser_adapter="services.discovery.sources.recruitee.Recruitee",
        collector_key="recruitee",
    ),
    PublicATSProviderContract(
        provider_id="smartrecruiters",
        tenant_evidence="services.ats_detection.board_links.smartrecruiters_board_tenants",
        endpoint_builder="services.company_discovery.ats_enrollment._smartrecruiters_endpoint",
        parser_adapter="services.discovery.sources.smartrecruiters.SmartRecruiters",
        collector_key="smartrecruiters",
    ),
    PublicATSProviderContract(
        provider_id="workable",
        tenant_evidence="services.ats_detection.board_links.workable_board_tenants",
        endpoint_builder="services.company_discovery.ats_enrollment._workable_endpoint",
        parser_adapter="services.discovery.sources.workable.Workable",
        collector_key="workable",
    ),
))


def public_ats_provider_contract(provider_id: str) -> PublicATSProviderContract | None:
    """Return an already validated contract; unknown providers stay unsupported."""
    return PUBLIC_ATS_PROVIDER_REGISTRY.get(provider_id)
