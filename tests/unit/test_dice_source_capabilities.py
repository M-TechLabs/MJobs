"""Dice remains an explicitly manual, ephemeral preview source."""

from services.discovery.sources import dice
from services.discovery.sources.contract import CollectionStrategy, SourceCapability
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
from apps.api import dice_preview as dice_api


def test_dice_capabilities_are_manual_and_discovery_only() -> None:
    declared = dice.capabilities()

    assert declared.strategy is CollectionStrategy.MANUAL
    assert declared.features == frozenset({SourceCapability.DISCOVERY})
    assert declared.supports(SourceCapability.DISCOVERY)
    assert not declared.supports(SourceCapability.JOB_DETAIL)
    assert not declared.supports(SourceCapability.SALARY)
    assert not declared.supports(SourceCapability.REMOTE_METADATA)
    assert not declared.supports(SourceCapability.APPLICATION_REDIRECT)
    assert not declared.supports(SourceCapability.DIRECT_APPLICATION)
    assert not declared.supports(SourceCapability.APPLICATION_STATUS)


def test_api_consumes_dice_provider_leaf_and_registry_excludes_it() -> None:
    assert dice_api.search_dice_jobs is dice.search_dice_jobs
    assert "dice" not in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
