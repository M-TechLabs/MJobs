"""Offline fail-closed validation for public ATS provider contracts."""
import pytest

from services.company_discovery.ats_provider_contracts import (
    PUBLIC_ATS_PROVIDER_REGISTRY,
    PublicATSProviderContract,
    PublicATSProviderRegistry,
    public_ats_provider_contract,
)
from services.company_discovery.ats_enrollment import _endpoint
from services.company_discovery.public_client import PublicFetchError
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY


def contract(provider="synthetic"):
    return PublicATSProviderContract(
        provider_id=provider,
        tenant_evidence="tests.fixtures.synthetic.tenant_evidence",
        endpoint_builder="tests.fixtures.synthetic.endpoint",
        parser_adapter="tests.fixtures.synthetic.Parser",
        collector_key=provider,
    )


def test_registered_public_ats_contracts_bind_evidence_endpoint_parser_and_collector():
    assert set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts) == {"greenhouse", "lever"}
    assert set(PUBLIC_ATS_PROVIDER_REGISTRY.contracts).issubset(
        DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
    for provider in ("greenhouse", "lever"):
        selected = public_ats_provider_contract(provider)
        assert selected is not None
        assert selected.tenant_evidence.startswith("services.ats_detection.board_links.")
        assert selected.endpoint_builder.startswith("services.company_discovery.ats_enrollment.")
        assert selected.parser_adapter.startswith("services.discovery.sources.")
        assert selected.collector_key == provider
    PUBLIC_ATS_PROVIDER_REGISTRY.validate_runtime(DEFAULT_SOURCE_ADAPTER_REGISTRY)


def test_contract_registry_is_immutable_and_unknown_vendors_are_not_enrolled():
    synthetic = PublicATSProviderRegistry((contract(),))
    assert synthetic.get("synthetic") == contract()
    assert public_ats_provider_contract("synthetic") is None
    assert _endpoint("example", "greenhouse") == (
        "https://boards-api.greenhouse.io/v1/boards/example/jobs")
    assert _endpoint("global:example", "lever") == "https://api.lever.co/v0/postings/example"
    with pytest.raises(PublicFetchError, match="COMPANY_ATS_ENUMERATION_UNSUPPORTED"):
        _endpoint("example", "synthetic")


@pytest.mark.parametrize("changes", [
    {"provider_id": ""},
    {"tenant_evidence": ""},
    {"endpoint_builder": "not-a-reference"},
    {"parser_adapter": ""},
    {"collector_key": "different"},
])
def test_contract_validation_fails_closed_for_missing_or_invalid_fields(changes):
    values = {
        "provider_id": "synthetic",
        "tenant_evidence": "tests.fixtures.synthetic.tenant_evidence",
        "endpoint_builder": "tests.fixtures.synthetic.endpoint",
        "parser_adapter": "tests.fixtures.synthetic.Parser",
        "collector_key": "synthetic",
    }
    values.update(changes)
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_INVALID"):
        PublicATSProviderRegistry((PublicATSProviderContract(**values),))


def test_contract_registry_rejects_duplicate_provider_declarations():
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_DUPLICATE"):
        PublicATSProviderRegistry((contract(), contract()))


def test_runtime_validation_rejects_unresolved_evidence_and_parser_bindings():
    synthetic_collectors = type("SyntheticRegistry", (), {
        "providers": lambda self: ("synthetic",),
    })()
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_REFERENCE_INVALID"):
        contract().validate_runtime(synthetic_collectors)
    with pytest.raises(ValueError, match="ATS_PROVIDER_CONTRACT_COLLECTOR_UNAVAILABLE"):
        PublicATSProviderRegistry((contract(),)).validate_runtime(
            type("EmptyRegistry", (), {"providers": lambda self: ()})())
