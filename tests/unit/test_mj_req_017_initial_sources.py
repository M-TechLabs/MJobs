"""Reconcile MJ-REQ-017's initial source targets with the live adapter registry."""
import json
from pathlib import Path

import pytest

from services.discovery.sources import dice
from services.discovery.sources.contract import SourceCapability
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    source_adapter,
)


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads(
    (ROOT / "tests/fixtures/mj_req_017_initial_sources.json").read_text(
        encoding="utf-8",
    )
)
INITIAL_ORDER = [
    "dice", "wwr", "wellfound", "hiringcafe", "workingnomads",
    "remoterocketship", "remoteok", "remotive", "builtin",
]
GROUPS = (
    "required_initial_providers", "discovered_sources", "employer_boards",
    "future_providers",
)


def all_rows():
    return [row for group in GROUPS for row in FIXTURE[group]]


def declaration_for(provider, monkeypatch):
    if provider == "dice":
        return dice.capabilities()
    if provider in {"browser", "accessibility"}:
        monkeypatch.setenv(
            "MJOBS_BROWSER_COLLECTION_ORIGINS",
            json.dumps({"fixture": "http://127.0.0.1:8765"}),
        )
        return source_adapter({"provider": provider, "tenant": "fixture"}).capabilities()
    if provider == "remoterocketship":
        return source_adapter({
            "provider": "remoterocketship", "tenant": "default",
            "sandbox_preview": True,
        }).capabilities()
    if provider in {"remotive", "remoteok", "wwr", "yubhub", "arbeitnow", "usajobs"}:
        return source_adapter({"provider": provider, "tenant": "default"}).capabilities()
    if provider == "greenhouse":
        return source_adapter({"provider": "greenhouse", "tenant": "acme"}).capabilities()
    if provider == "lever":
        return source_adapter({"provider": "lever", "tenant": "global:acme"}).capabilities()
    if provider in {"recruitee", "workable"}:
        return source_adapter({"provider": provider, "tenant": "acme"}).capabilities()
    if provider == "smartrecruiters":
        return source_adapter({"provider": provider, "tenant": "acme"}).capabilities()
    if provider == "testedrecruits":
        return source_adapter({
            "provider": "testedrecruits", "tenant": "7/acme-company",
        }).capabilities()
    raise AssertionError(f"unexpected registered provider {provider}")


def test_fixture_covers_the_required_initial_providers_and_issue_mapping():
    assert FIXTURE["requirement_id"] == "MJ-REQ-017"
    assert FIXTURE["parent_issue"] == 18
    initial = FIXTURE["required_initial_providers"]
    assert [row["provider"] for row in initial] == INITIAL_ORDER
    assert [row["name"] for row in initial] == [
        "Dice", "We Work Remotely", "Wellfound", "HiringCafe", "Working Nomads",
        "Remote Rocketship", "Remote OK", "Remotive", "Built In",
    ]

    issue_map = json.loads(
        (ROOT / "planning/GITHUB_ISSUE_MAP.json").read_text(encoding="utf-8"),
    )["issues"]
    for row in all_rows():
        requirement = row.get("child_requirement")
        issue = row.get("issue")
        if requirement is None:
            assert issue is None
            continue
        assert issue_map[requirement] == issue
        assert issue > 0

    rows = all_rows()
    assert len({row["provider"] for row in rows}) == len(rows)
    future = {row["provider"] for row in FIXTURE["future_providers"]}
    assert future == {"linkedin", "indeed", "ziprecruiter", "glassdoor", "monster"}


def test_every_reconciled_record_has_existing_evidence_or_a_linked_pending_pr():
    for row in all_rows():
        assert row["disposition"]
        assert isinstance(row["registered"], bool)
        assert row["evidence"] or row["pending_prs"]
        for path in row["evidence"]:
            assert (ROOT / path).is_file(), path
        assert all(
            type(pr) is int and pr > 0 for pr in row["pending_prs"]
        )


def test_registry_membership_and_declared_capabilities_match_current_main(monkeypatch):
    registered = set(DEFAULT_SOURCE_ADAPTER_REGISTRY.providers())
    rows = all_rows()
    assert registered == {
        row["provider"] for row in rows if row["registered"]
    }

    for row in rows:
        provider = row["provider"]
        if not row["registered"]:
            assert row["disposition"].startswith("BLOCKED") or (
                provider == "dice" and row["disposition"] == "MANUAL_PREVIEW_ONLY"
            )
            if provider == "dice":
                declaration = dice.capabilities()
                assert declaration.strategy.value == row["strategy"]
                assert sorted(
                    feature.value for feature in declaration.features
                ) == row["features"]
            else:
                assert row["strategy"] == "DISABLED"
                assert row["features"] == []
                with pytest.raises(SourceError, match="^SOURCE_UNSUPPORTED$"):
                    source_adapter({"provider": provider, "tenant": "default"})
            continue

        declaration = declaration_for(provider, monkeypatch)
        assert declaration.strategy.value == row["strategy"], provider
        assert sorted(
            feature.value for feature in declaration.features
        ) == row["features"], provider
        assert not declaration.supports(SourceCapability.DIRECT_APPLICATION), provider
        assert not declaration.supports(SourceCapability.APPLICATION_STATUS), provider


def test_dice_is_manual_preview_only_and_absent_from_the_collector_registry():
    declared = dice.capabilities()
    assert declared.strategy.value == "MANUAL"
    assert declared.features == frozenset({SourceCapability.DISCOVERY})
    assert "dice" not in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    with pytest.raises(SourceError, match="^SOURCE_UNSUPPORTED$"):
        source_adapter({"provider": "dice", "tenant": "default"})


def test_remote_rocketship_requires_explicit_sandbox_and_refuses_live_credentials():
    with pytest.raises(SourceError, match="^SOURCE_PREVIEW_NOT_ENABLED$"):
        source_adapter({"provider": "remoterocketship", "tenant": "default"})
    with pytest.raises(SourceError, match="^SOURCE_CREDENTIALS_UNSUPPORTED$"):
        source_adapter({
            "provider": "remoterocketship", "tenant": "default",
            "sandbox_preview": True, "api_key": "fixture",
        })
    declaration = source_adapter({
        "provider": "remoterocketship", "tenant": "default",
        "sandbox_preview": True,
    }).capabilities()
    assert declaration.strategy.value == "MANUAL"
    assert declaration.features == frozenset({SourceCapability.DISCOVERY})
