"""Deterministic, fixture-tested adapter confidence for MJ-REQ-140.

Owner decision (2026-12-24): adapter confidence is a fixed score on the
existing 0-100 scale (the 0.96 example in MJ-REQ-150 means 96), derived only
from the abilities each adapter has been tested to have. An adapter whose
capability record is unknown, partial, malformed or stale fails closed.

Scoring rubric
--------------
Every declared adapter capability outcome must be covered by an explicit
fixture test reference in a record bound to the exact loaded adapter source
revision and capability declaration. Only declared ``True`` capabilities earn
points; capabilities declared ``False`` are known-unsupported and earn none.

Fixed weights (sum 100):

    route_normalization             10
    form_metadata_extraction        20
    human_review_for_uncertainty    20
    mock_fixture_upload             30
    document_upload                 10
    live_form_interaction            5
    submission                       5

The four review-first capabilities total 80, matching the existing default
submission-admission threshold (``Policy.minimum_confidence = 80``) for the
controlled user-reviewed fixture flow. The remaining 20 points belong to
abilities no current adapter has been tested to have; without them the score
is below the 96 auto-submit threshold, and automatic final submission remains
outside 1.0 and disabled. Automatic submission is never granted by this
module: it produces a score only.

Unknown, stale and malformed records score 0. A fresh but partial record is
capped at 79, below the default admission threshold. Every failure mode
therefore fails closed at both the configured admission gate and the
MJ-REQ-150 rule threshold.
"""
from __future__ import annotations

import hashlib
from importlib import import_module
import json
import sys
from dataclasses import dataclass
from types import MappingProxyType, ModuleType
from typing import Mapping

STATUS_VERIFIED = "VERIFIED"
STATUS_PARTIAL = "PARTIAL"
STATUS_UNKNOWN = "UNKNOWN"
STATUS_STALE = "STALE"

CAPABILITY_WEIGHTS: Mapping[str, int] = MappingProxyType({
    "route_normalization": 10,
    "form_metadata_extraction": 20,
    "human_review_for_uncertainty": 20,
    "mock_fixture_upload": 30,
    "document_upload": 10,
    "live_form_interaction": 5,
    "submission": 5,
})
REQUIRED_CAPABILITIES = frozenset(CAPABILITY_WEIGHTS)
PARTIAL_CONFIDENCE_CAP = 79
MAXIMUM_CONFIDENCE = 100
_PROVIDER_REVIEW_SOURCE_MODULES = MappingProxyType({
    "ashby": (
        "services.applications.form_analysis",
        "services.applications.semantic_fields",
        "services.applications.form_html_context",
        "services.applications.form_review",
        "services.applications.form_review_providers",
        "services.applications.adapters.generic_html",
    ),
})

REASON_VERIFIED = "ADAPTER_CONFIDENCE_VERIFIED"
REASON_RECORD_UNKNOWN = "ADAPTER_CONFIDENCE_RECORD_UNKNOWN"
REASON_RECORD_STALE = "ADAPTER_CONFIDENCE_RECORD_STALE"
REASON_RECORD_PARTIAL = "ADAPTER_CONFIDENCE_RECORD_PARTIAL"
REASON_RECORD_INVALID = "ADAPTER_CONFIDENCE_RECORD_INVALID"
REASON_DECLARATION_INVALID = "ADAPTER_CONFIDENCE_DECLARATION_INVALID"
REASON_CAPABILITY_UNKNOWN = "ADAPTER_CONFIDENCE_CAPABILITY_UNKNOWN"
REASON_EVIDENCE_INVALID = "ADAPTER_CONFIDENCE_EVIDENCE_INVALID"
REASON_REVISION_UNAVAILABLE = "ADAPTER_CONFIDENCE_REVISION_UNAVAILABLE"


class AdapterConfidenceError(ValueError):
    """Stable fail-closed error raised while reading an adapter contract."""


@dataclass(frozen=True)
class FixtureCapabilityRecord:
    """Reviewed fixture-test evidence bound to one adapter contract revision."""

    provider: str
    adapter_revision: str
    declared_capabilities: Mapping[str, bool]
    fixture_tests: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class AdapterConfidence:
    """Score plus a value-free explanation of exactly how it was derived."""

    provider: str | None
    score: int
    status: str
    verified_capabilities: tuple[str, ...]
    untested_capabilities: tuple[str, ...]
    unsupported_capabilities: tuple[str, ...]
    unearned_capabilities: tuple[str, ...]
    earned_points: Mapping[str, int]
    reasons: tuple[str, ...]
    adapter_revision: str | None = None

    def as_dict(self) -> dict:
        return {
            "provider": self.provider,
            "score": self.score,
            "status": self.status,
            "verified_capabilities": list(self.verified_capabilities),
            "untested_capabilities": list(self.untested_capabilities),
            "unsupported_capabilities": list(self.unsupported_capabilities),
            "unearned_capabilities": list(self.unearned_capabilities),
            "earned_points": dict(self.earned_points),
            "reasons": list(self.reasons),
            "adapter_revision": self.adapter_revision,
            "rubric_weights": dict(CAPABILITY_WEIGHTS),
            "partial_score_cap": PARTIAL_CONFIDENCE_CAP,
        }


def _implementation(adapter):
    implementation = getattr(adapter, "implementation", adapter)
    if implementation is None:
        return adapter
    wrapper_provider = getattr(adapter, "provider", None)
    if wrapper_provider is not None and implementation is not adapter:
        if not isinstance(wrapper_provider, str) or wrapper_provider != getattr(
                implementation, "provider", None):
            raise AdapterConfidenceError("ADAPTER_CONFIDENCE_PROVIDER_MISMATCH")
    return implementation


def _stable_declaration(adapter) -> tuple[str, dict[str, bool]]:
    provider = getattr(adapter, "provider", None)
    if (not isinstance(provider, str) or not provider
            or not provider.isascii()):
        raise AdapterConfidenceError(REASON_DECLARATION_INVALID)
    capabilities = getattr(adapter, "capabilities", None)
    if not callable(capabilities):
        raise AdapterConfidenceError(REASON_DECLARATION_INVALID)
    try:
        declared = capabilities()
    except Exception as error:  # noqa: BLE001 - fail closed on untrusted adapters.
        raise AdapterConfidenceError(REASON_DECLARATION_INVALID) from error
    if not isinstance(declared, Mapping):
        raise AdapterConfidenceError(REASON_DECLARATION_INVALID)
    normalized: dict[str, bool] = {}
    for key, value in declared.items():
        if not isinstance(key, str) or not key or not key.isascii():
            raise AdapterConfidenceError(REASON_DECLARATION_INVALID)
        if type(value) is not bool:
            raise AdapterConfidenceError(REASON_DECLARATION_INVALID)
        normalized[key] = value
    return provider, normalized


def _adapter_source_files(adapter) -> list[list[str]]:
    """Hash adapter sources and provider-specific static review dependencies."""
    adapter_type = type(adapter)
    pending = [
        base.__module__ for base in adapter_type.__mro__ if base is not object
    ]
    pending.extend(_PROVIDER_REVIEW_SOURCE_MODULES.get(
        getattr(adapter, "provider", None), (),
    ))
    visited: set[str] = set()
    hashes: dict[str, str] = {}
    while pending:
        module_name = pending.pop()
        if not isinstance(module_name, str) or module_name in visited:
            continue
        visited.add(module_name)
        module = sys.modules.get(module_name)
        if not isinstance(module, ModuleType):
            try:
                module = import_module(module_name)
            except Exception as error:  # noqa: BLE001 - revision fails closed.
                raise AdapterConfidenceError(REASON_REVISION_UNAVAILABLE) from error
        if not isinstance(module, ModuleType):
            raise AdapterConfidenceError(REASON_REVISION_UNAVAILABLE)
        source_file = getattr(module, "__file__", None)
        if not isinstance(source_file, str) or not source_file.endswith(".py"):
            raise AdapterConfidenceError(REASON_REVISION_UNAVAILABLE)
        try:
            with open(source_file, "rb") as handle:
                hashes[module_name] = hashlib.sha256(handle.read()).hexdigest()
        except OSError as error:
            raise AdapterConfidenceError(REASON_REVISION_UNAVAILABLE) from error
        for value in vars(module).values():
            try:
                value_module = getattr(value, "__module__", None)
            except Exception:  # noqa: BLE001 - ignore exotic module globals.
                continue
            if (isinstance(value_module, str)
                    and value_module.startswith("services.applications.adapters.")
                    and value_module not in visited):
                pending.append(value_module)
    return [[name, hashes[name]] for name in sorted(hashes)]


def adapter_contract_revision(adapter) -> str:
    """Return the exact revision bound by a capability record.

    The digest covers the loaded capability declaration, adapter hierarchy,
    referenced adapter helpers, and provider-specific shared form-review
    dependencies. Any change invalidates prior fixture evidence.
    """
    implementation = _implementation(adapter)
    provider, declared = _stable_declaration(implementation)
    if set(declared) != REQUIRED_CAPABILITIES:
        unknown = sorted(set(declared) - REQUIRED_CAPABILITIES)
        missing = sorted(REQUIRED_CAPABILITIES - set(declared))
        if unknown:
            raise AdapterConfidenceError(REASON_CAPABILITY_UNKNOWN)
        if missing:
            raise AdapterConfidenceError(REASON_DECLARATION_INVALID)
    payload = {
        "schema": 1,
        "provider": provider,
        "declaration": [[key, declared[key]] for key in sorted(declared)],
        "sources": _adapter_source_files(implementation),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False).encode("ascii")
    return hashlib.sha256(
        b"mjobs-adapter-contract-revision-v1\0" + encoded).hexdigest()


def _failure(provider, status, reasons, *, revision=None,
             untested=(), unsupported=()) -> AdapterConfidence:
    return AdapterConfidence(
        provider=provider if isinstance(provider, str) else None,
        score=0,
        status=status,
        verified_capabilities=(),
        untested_capabilities=tuple(untested),
        unsupported_capabilities=tuple(unsupported),
        unearned_capabilities=(),
        earned_points=MappingProxyType({}),
        reasons=tuple(dict.fromkeys(reasons)),
        adapter_revision=revision if isinstance(revision, str) else None,
    )


def derive_adapter_confidence(
        adapter, *, records: Mapping[str, FixtureCapabilityRecord] | None = None,
) -> AdapterConfidence:
    """Derive the fixed 0-100 confidence score for one loaded adapter."""
    try:
        implementation = _implementation(adapter)
    except AdapterConfidenceError as error:
        return _failure(None, STATUS_UNKNOWN, (str(error),))
    provider = getattr(implementation, "provider", None)
    try:
        provider, declared = _stable_declaration(implementation)
    except AdapterConfidenceError as error:
        return _failure(provider, STATUS_UNKNOWN, (str(error),))

    unknown = sorted(set(declared) - REQUIRED_CAPABILITIES)
    missing = sorted(REQUIRED_CAPABILITIES - set(declared))
    if unknown:
        return _failure(provider, STATUS_UNKNOWN, (REASON_CAPABILITY_UNKNOWN,))
    if missing:
        return _failure(provider, STATUS_UNKNOWN, (REASON_DECLARATION_INVALID,))

    try:
        revision = adapter_contract_revision(implementation)
    except AdapterConfidenceError as error:
        return _failure(provider, STATUS_STALE, (str(error),))

    registry = FIXTURE_CAPABILITY_RECORDS if records is None else records
    if not isinstance(registry, Mapping):
        return _failure(provider, STATUS_UNKNOWN, (REASON_RECORD_INVALID,),
                        revision=revision)
    record = registry.get(provider)
    if record is None:
        return _failure(provider, STATUS_UNKNOWN, (REASON_RECORD_UNKNOWN,),
                        revision=revision)
    if not isinstance(record, FixtureCapabilityRecord):
        return _failure(provider, STATUS_UNKNOWN, (REASON_RECORD_INVALID,),
                        revision=revision)
    if (not isinstance(record.provider, str)
            or record.provider != provider):
        return _failure(provider, STATUS_STALE, (REASON_RECORD_STALE,),
                        revision=revision)
    if (not isinstance(record.adapter_revision, str)
            or record.adapter_revision != revision):
        return _failure(provider, STATUS_STALE, (REASON_RECORD_STALE,),
                        revision=revision)

    record_declared = record.declared_capabilities
    if not isinstance(record_declared, Mapping):
        return _failure(provider, STATUS_UNKNOWN, (REASON_RECORD_INVALID,),
                        revision=revision)
    unknown_record_keys = sorted(set(record_declared) - REQUIRED_CAPABILITIES)
    if unknown_record_keys:
        return _failure(provider, STATUS_UNKNOWN, (REASON_CAPABILITY_UNKNOWN,),
                        revision=revision)
    if (set(record_declared) != REQUIRED_CAPABILITIES
            or any(type(record_declared[key]) is not bool
                   for key in record_declared)
            or {key: record_declared[key] for key in REQUIRED_CAPABILITIES}
            != declared):
        return _failure(provider, STATUS_STALE, (REASON_RECORD_STALE,),
                        revision=revision)

    fixture_tests = record.fixture_tests
    if not isinstance(fixture_tests, Mapping):
        return _failure(provider, STATUS_UNKNOWN, (REASON_RECORD_INVALID,),
                        revision=revision)
    if set(fixture_tests) - REQUIRED_CAPABILITIES:
        return _failure(provider, STATUS_UNKNOWN, (REASON_CAPABILITY_UNKNOWN,),
                        revision=revision)

    evidence_cache: dict[str, tuple[str, ...]] = {}
    missing_evidence: list[str] = []
    for capability in sorted(REQUIRED_CAPABILITIES):
        if capability not in fixture_tests:
            missing_evidence.append(capability)
            continue
        raw = fixture_tests[capability]
        if not isinstance(raw, (tuple, list)) or any(
                not isinstance(item, str) or not item or not item.isascii()
                for item in raw):
            return _failure(provider, STATUS_UNKNOWN,
                            (REASON_EVIDENCE_INVALID,), revision=revision)
        if not raw:
            missing_evidence.append(capability)
            continue
        evidence_cache[capability] = tuple(raw)

    verified = tuple(sorted(
        capability for capability in REQUIRED_CAPABILITIES
        if declared[capability] is True and capability in evidence_cache))
    unsupported = tuple(sorted(
        capability for capability in REQUIRED_CAPABILITIES
        if declared[capability] is False))
    untested = tuple(sorted(set(missing_evidence)))
    unearned = tuple(sorted(
        capability for capability in REQUIRED_CAPABILITIES
        if declared[capability] is True and capability not in evidence_cache))
    earned = MappingProxyType({
        capability: CAPABILITY_WEIGHTS[capability] for capability in verified
    })
    total = sum(earned.values())

    if untested or unearned:
        score = min(total, PARTIAL_CONFIDENCE_CAP)
        return AdapterConfidence(
            provider=provider,
            score=score,
            status=STATUS_PARTIAL,
            verified_capabilities=verified,
            untested_capabilities=untested,
            unsupported_capabilities=unsupported,
            unearned_capabilities=unearned,
            earned_points=earned,
            reasons=(REASON_RECORD_PARTIAL,),
            adapter_revision=revision,
        )
    return AdapterConfidence(
        provider=provider,
        score=min(total, MAXIMUM_CONFIDENCE),
        status=STATUS_VERIFIED,
        verified_capabilities=verified,
        untested_capabilities=(),
        unsupported_capabilities=unsupported,
        unearned_capabilities=(),
        earned_points=earned,
        reasons=(REASON_VERIFIED,),
        adapter_revision=revision,
    )


def explain_adapter_confidence(
        adapter, *, records: Mapping[str, FixtureCapabilityRecord] | None = None,
) -> dict:
    """Return the score, status, evidence breakdown and fixed rubric as data."""
    return derive_adapter_confidence(adapter, records=records).as_dict()


def _record(provider: str, revision: str) -> FixtureCapabilityRecord:
    declared = {
        "route_normalization": True,
        "form_metadata_extraction": True,
        "human_review_for_uncertainty": True,
        "mock_fixture_upload": True,
        "document_upload": False,
        "live_form_interaction": False,
        "submission": False,
    }
    if provider == "greenhouse":
        tests = {
            "route_normalization": (
                "tests/unit/test_greenhouse_adapter_346.py",
                "tests/unit/test_greenhouse_application_adapter.py",
            ),
            "form_metadata_extraction": (
                "tests/unit/test_greenhouse_adapter_346.py",
                "tests/integration/test_owned_ats_execution.py",
            ),
            "human_review_for_uncertainty": (
                "tests/unit/test_greenhouse_adapter_346.py",
                "tests/unit/test_greenhouse_application_adapter.py",
            ),
            "mock_fixture_upload": (
                "tests/browser/test_owned_ats_fixture.py",
                "tests/integration/test_owned_ats_execution.py",
            ),
            "document_upload": (
                "tests/unit/test_greenhouse_adapter_346.py",
                "tests/unit/test_greenhouse_application_adapter.py",
            ),
            "live_form_interaction": (
                "tests/unit/test_greenhouse_adapter_346.py",
                "tests/unit/test_greenhouse_application_adapter.py",
            ),
            "submission": (
                "tests/unit/test_greenhouse_adapter_346.py",
                "tests/unit/test_greenhouse_application_adapter.py",
            ),
        }
    elif provider == "lever":
        tests = {
            "route_normalization": (
                "tests/unit/test_lever_adapter_347.py",
                "tests/unit/test_lever_application_adapter.py",
            ),
            "form_metadata_extraction": (
                "tests/unit/test_lever_adapter_347.py",
                "tests/integration/test_owned_ats_execution.py",
            ),
            "human_review_for_uncertainty": (
                "tests/unit/test_lever_adapter_347.py",
                "tests/unit/test_lever_application_adapter.py",
            ),
            "mock_fixture_upload": (
                "tests/browser/test_owned_ats_fixture.py",
                "tests/integration/test_owned_ats_execution.py",
            ),
            "document_upload": (
                "tests/unit/test_lever_adapter_347.py",
                "tests/unit/test_lever_application_adapter.py",
            ),
            "live_form_interaction": (
                "tests/unit/test_lever_adapter_347.py",
                "tests/unit/test_lever_application_adapter.py",
            ),
            "submission": (
                "tests/unit/test_lever_adapter_347.py",
                "tests/unit/test_lever_application_adapter.py",
            ),
        }
    elif provider == "ashby":
        tests = {
            "route_normalization": (
                "tests/unit/test_ashby_application_adapter.py",
            ),
            "form_metadata_extraction": (
                "tests/unit/test_ashby_application_adapter.py",
                "tests/integration/test_ashby_owned_dry_run_225.py",
                "tests/unit/test_application_form_review_providers.py",
            ),
            "human_review_for_uncertainty": (
                "tests/unit/test_ashby_application_adapter.py",
                "tests/unit/test_application_form_review_providers.py",
            ),
            "mock_fixture_upload": (
                "tests/integration/test_ashby_owned_dry_run_225.py",
            ),
            "document_upload": (
                "tests/unit/test_ashby_application_adapter.py",
                "tests/integration/test_ashby_owned_dry_run_225.py",
            ),
            "live_form_interaction": (
                "tests/unit/test_ashby_application_adapter.py",
                "tests/integration/test_ashby_owned_dry_run_225.py",
            ),
            "submission": (
                "tests/unit/test_ashby_application_adapter.py",
                "tests/integration/test_ashby_owned_dry_run_225.py",
            ),
        }
    else:
        raise ValueError("unsupported provider")
    return FixtureCapabilityRecord(
        provider=provider,
        adapter_revision=revision,
        declared_capabilities=MappingProxyType(declared),
        fixture_tests=MappingProxyType({key: tuple(value) for key, value in tests.items()}),
    )


# Filled with the exact loaded contract revisions for the two fixture-tested
# adapters and Ashby (dry-run only). Any adapter source or declaration change
# invalidates these records until fixture evidence is re-reviewed.
FIXTURE_CAPABILITY_RECORDS: Mapping[str, FixtureCapabilityRecord] = MappingProxyType({
    "ashby": _record(
        "ashby",
        "5ebe1b790a9bc1789d98924c4b4cc4161716f4db4cad18892f31b0a90b751ac5",
    ),
    "greenhouse": _record(
        "greenhouse",
        "129cfe7bd74a4b0d2f8716433e315a46f35b792c8e837eb8f682fdc658360c1c",
    ),
    "lever": _record(
        "lever",
        "7b71c95d16745731c295eb166a3e15c2bde0d94c2b71e85db4b956178b032b23",
    ),
})
