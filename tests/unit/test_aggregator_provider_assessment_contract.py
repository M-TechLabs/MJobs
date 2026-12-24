"""MJ-REF-035 literal Google Jobs and Glassdoor assessment contract.

Synthetic only: reads the committed audit record and mutates in-memory copies.
No provider, network, credential, browser or Docker execution is involved.
"""
import copy
import json
from pathlib import Path

import pytest

from services.discovery.sources.contract import (
    CollectionStrategy,
    SourceCapabilities,
    SourceCapability,
)
from services.discovery.sources.errors import SourceError
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    SourceAdapterRegistry,
    source_adapter,
)
from services.company_discovery.aggregator_assessment import (
    ASSESSED_AGGREGATOR_PROVIDER_IDS,
    CIRCUMVENTION_MECHANISMS,
    PROVIDER_CLASSIFICATIONS,
    TRANSPORT_POLICY_KEYS,
    normalize_offline_fixture,
    source_capability_contract,
    validate_assessment_catalog,
    validate_collection_transport_policy,
    validate_offline_fixture_result,
    validate_provider_assessment,
)


ROOT = Path(__file__).resolve().parents[2]
AUDIT_PATH = ROOT / "docs/evidence/2026-12-06-aggregator-source-breadth.json"

GOOGLE_CLAIM = "Neither documents a retrieval API for Google Jobs search results."
GOOGLE_INDEXING_FINDING = "does not return Google Jobs listings"
GLASSDOOR_CLAIMS = (
    "No MJobs approval, current API specification, or credentials are available, so collection remains disabled.",
    "Public page access does not authorize scraping.",
)
GLASSDOOR_TERMS_URL = "https://www.glassdoor.com/crs/api/glassdoor-public-api-terms.pdf"


def _load_provider(provider_id):
    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    matches = [record for record in audit["providers"] if record["provider_id"] == provider_id]
    assert len(matches) == 1, provider_id
    return matches[0]


def _collection_violations(record):
    """Synthetic contract: a provider recorded as not collectable must show no collection signal."""
    violations = []
    if record["stable_mjobs_collection_path"] is not False:
        violations.append("stable_mjobs_collection_path")
    if record["adapter"]["enabled"] is not False:
        violations.append("adapter.enabled")
    if record["adapter"]["collection_strategy"] != "DISABLED":
        violations.append("adapter.collection_strategy")
    if record["adapter"]["health_state"] != "DISABLED":
        violations.append("adapter.health_state")
    if any(record["capabilities"].values()):
        violations.append("capabilities")
    return violations


def test_google_jobs_literal_assessment_and_indexing_evidence_are_recorded():
    record = _load_provider("google_jobs")

    assert record["classification"] == "NO_PUBLIC_RETRIEVAL_PATH"
    assert GOOGLE_CLAIM in record["assessment"]
    indexing = [item for item in record["evidence"] if item["title"] == "Using the Indexing API"]
    assert len(indexing) == 1
    assert GOOGLE_INDEXING_FINDING in indexing[0]["finding"]
    assert _collection_violations(record) == []


def test_glassdoor_literal_assessment_keeps_collection_disabled_without_approval():
    record = _load_provider("glassdoor")

    assert record["classification"] == "ACCEPTED_SITE_APPROVAL_REQUIRED"
    for claim in GLASSDOOR_CLAIMS:
        assert claim in record["assessment"]
    assert any(item["url"] == GLASSDOOR_TERMS_URL for item in record["evidence"])
    assert _collection_violations(record) == []


def test_synthetic_google_record_granting_retrieval_is_rejected():
    synthetic = copy.deepcopy(_load_provider("google_jobs"))
    synthetic["adapter"]["enabled"] = True
    synthetic["adapter"]["collection_strategy"] = "API"
    synthetic["capabilities"]["DISCOVERY"] = True

    assert _collection_violations(synthetic) == [
        "adapter.enabled",
        "adapter.collection_strategy",
        "capabilities",
    ]


def test_synthetic_glassdoor_enablement_without_approval_is_rejected():
    synthetic = copy.deepcopy(_load_provider("glassdoor"))
    synthetic["stable_mjobs_collection_path"] = True
    synthetic["adapter"]["enabled"] = True
    synthetic["adapter"]["health_state"] = "HEALTHY"
    synthetic["capabilities"]["JOB_DETAIL"] = True

    assert _collection_violations(synthetic) == [
        "stable_mjobs_collection_path",
        "adapter.enabled",
        "adapter.health_state",
        "capabilities",
    ]


@pytest.mark.parametrize("provider_id", ["google_jobs", "indeed", "linkedin", "ziprecruiter", "glassdoor"])
def test_assessment_contract_exposes_only_disabled_capabilities(provider_id):
    record = validate_provider_assessment(_load_provider(provider_id))

    assert record["provider_id"] == provider_id
    assert record["stable_mjobs_collection_path"] is False
    assert all(value is False for value in record["capabilities"].values())
    assert record["adapter"]["collection_strategy"] == "DISABLED"


@pytest.mark.parametrize("mutation,expected", [
    (lambda row: row.update(stable_mjobs_collection_path=True), "AGGREGATOR_COLLECTION_PATH_UNAPPROVED"),
    (lambda row: row["capabilities"].update(DISCOVERY=True), "AGGREGATOR_CAPABILITIES_UNSUPPORTED"),
    (lambda row: row["evidence"].__setitem__(0, {"url": "http://example.invalid"}), "AGGREGATOR_EVIDENCE_INVALID"),
])
def test_synthetic_unsupported_path_and_capability_mutations_fail_closed(mutation, expected):
    record = copy.deepcopy(_load_provider("google_jobs"))
    mutation(record)

    with pytest.raises(ValueError, match=expected):
        validate_provider_assessment(record)


def _fixture(*, provider_id="google_jobs", **overrides):
    raw = {
        "title": "Synthetic Platform Engineer",
        "company": "Example Systems",
        "location": "Remote",
        "job_url": "https://jobs.example.invalid/posting/42",
        "application_url": "https://careers.example.invalid/apply/42",
    }
    raw.update(overrides)
    return {"fixture_only": True, "provider_id": provider_id, "raw_payload": raw}


def test_offline_fixture_maps_canonical_fields_and_digest_only_provenance():
    result = normalize_offline_fixture(_load_provider("google_jobs"), _fixture())

    assert result["provider_id"] == "google_jobs"
    assert result["canonical_job"]["title"] == "Synthetic Platform Engineer"
    assert result["canonical_job"]["company_name"] == "Example Systems"
    assert result["canonical_job"]["normalized_company_name"] == "example systems"
    assert result["canonical_job"]["location_text"] == "Remote"
    assert result["canonical_job"]["attributes"]["synthetic_fixture_only"] is True
    assert result["collection_state"] == "SYNTHETIC_FIXTURE_ONLY"
    assert result["source_health"] == "NOT_RUN"
    assert result["raw_provenance"]["kind"] == "SYNTHETIC_FIXTURE"
    assert result["raw_provenance"]["provider_id"] == "google_jobs"
    assert result["raw_provenance"]["assessment_classification"] == "NO_PUBLIC_RETRIEVAL_PATH"
    assert result["raw_provenance"]["stable_mjobs_collection_path"] is False
    assert len(result["raw_provenance"]["sha256"]) == 64
    assert result["raw_provenance"]["raw_content_retained"] is False
    assert result["raw_provenance"]["provider_collected"] is False
    assert "raw_payload" not in result


def test_offline_fixture_digest_is_stable_for_mapping_order_and_tracks_raw_change():
    assessment = _load_provider("indeed")
    original = _fixture(provider_id="indeed")
    reordered = {"fixture_only": True, "provider_id": "indeed",
                 "raw_payload": dict(reversed(list(original["raw_payload"].items())))}
    changed = _fixture(provider_id="indeed", title="Synthetic Staff Platform Engineer")

    first = normalize_offline_fixture(assessment, original)
    second = normalize_offline_fixture(assessment, reordered)
    third = normalize_offline_fixture(assessment, changed)

    assert first["raw_provenance"]["sha256"] == second["raw_provenance"]["sha256"]
    assert first["raw_provenance"]["sha256"] != third["raw_provenance"]["sha256"]


@pytest.mark.parametrize("fixture,expected", [
    ({"raw_payload": {}}, "AGGREGATOR_FIXTURE_MARKER_REQUIRED"),
    (_fixture(job_url="http://jobs.example.invalid/posting/42"), "AGGREGATOR_FIXTURE_URL_INVALID"),
    (_fixture(application_url="https://user:pass@careers.example.invalid/apply/42"), "AGGREGATOR_FIXTURE_URL_INVALID"),
    (_fixture(title="  "), "AGGREGATOR_FIXTURE_REQUIRED_FIELD_INVALID"),
    ({"fixture_only": True, "provider_id": "google_jobs",
      "raw_payload": {"content": "x" * 65537}}, "AGGREGATOR_FIXTURE_PAYLOAD_TOO_LARGE"),
])
def test_offline_fixture_rejects_missing_marker_malformed_values_and_unbounded_payload(fixture, expected):
    with pytest.raises(ValueError, match=expected):
        normalize_offline_fixture(_load_provider("google_jobs"), fixture)


def test_offline_fixture_rejects_assessment_provider_mismatch_and_extra_envelope_fields():
    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_PROVIDER_MISMATCH"):
        normalize_offline_fixture(_load_provider("google_jobs"), _fixture(provider_id="indeed"))

    malformed = _fixture()
    malformed["provider_claim"] = "untrusted"
    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_ENVELOPE_INVALID"):
        normalize_offline_fixture(_load_provider("google_jobs"), malformed)


def test_offline_fixture_rejects_non_object_payload():
    fixture = {"fixture_only": True, "provider_id": "google_jobs", "raw_payload": []}
    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_PAYLOAD_INVALID"):
        normalize_offline_fixture(_load_provider("google_jobs"), fixture)


def test_offline_fixture_rejects_assessment_that_claims_provider_enablement():
    assessment = copy.deepcopy(_load_provider("google_jobs"))
    assessment["adapter"]["enabled"] = True

    with pytest.raises(ValueError, match="AGGREGATOR_ADAPTER_MUST_REMAIN_DISABLED"):
        normalize_offline_fixture(assessment, _fixture())


def _audit_providers():
    return json.loads(AUDIT_PATH.read_text(encoding="utf-8"))["providers"]


def test_complete_audit_catalog_validates_and_matches_production_disabled_contract():
    catalog = validate_assessment_catalog(_audit_providers())

    assert tuple(record["provider_id"] for record in catalog) == tuple(
        sorted(PROVIDER_CLASSIFICATIONS))
    expected_capabilities = {capability.value for capability in SourceCapability}
    for record in catalog:
        contract = source_capability_contract(record)
        assert contract == SourceCapabilities(CollectionStrategy.DISABLED, frozenset())
        assert contract.as_dict() == {
            "strategy": "DISABLED",
            "capabilities": [],
            **{capability.value.casefold(): False for capability in SourceCapability},
        }
        assert set(record["capabilities"]) == expected_capabilities
        assert record["stable_mjobs_collection_path"] is False


@pytest.mark.parametrize("mutate,expected", [
    (lambda rows: rows.pop(), "AGGREGATOR_CATALOG_INCOMPLETE"),
    (lambda rows: rows.__setitem__(1, copy.deepcopy(rows[0])), "AGGREGATOR_CATALOG_DUPLICATE"),
    (lambda rows: rows.__setitem__(0, {"provider_id": "monster"}), "AGGREGATOR_COLLECTION_PATH_UNAPPROVED"),
])
def test_incomplete_duplicate_or_unknown_assessment_catalog_fails_closed(mutate, expected):
    rows = _audit_providers()
    mutate(rows)

    with pytest.raises(ValueError, match=expected):
        validate_assessment_catalog(rows)


@pytest.mark.parametrize("catalog", [None, {}, "providers", [], _audit_providers()[:4]])
def test_non_collection_or_wrong_size_catalog_fails_closed(catalog):
    with pytest.raises(ValueError, match="AGGREGATOR_CATALOG_INCOMPLETE"):
        validate_assessment_catalog(catalog)


@pytest.mark.parametrize("mutation,expected", [
    (lambda row: row.__setitem__("provider_id", ["not", "hashable"]),
     "AGGREGATOR_COLLECTION_PATH_UNAPPROVED"),
    (lambda row: row.__setitem__("classification", "BETA_CLIENT_RESTRICTED"),
     "AGGREGATOR_COLLECTION_PATH_UNAPPROVED"),
    (lambda row: row["adapter"].__setitem__("proxy_rotation", True),
     "AGGREGATOR_ADAPTER_MUST_REMAIN_DISABLED"),
    (lambda row: row["evidence"].__setitem__(0, {"title": "Missing finding",
                                                 "url": "https://example.invalid"}),
     "AGGREGATOR_EVIDENCE_INVALID"),
    (lambda row: row["evidence"].__setitem__(0, {"title": " ",
                                                 "url": "https://example.invalid",
                                                 "finding": "Blank title"}),
     "AGGREGATOR_EVIDENCE_INVALID"),
    (lambda row: row["evidence"].__setitem__(0, {
        "title": "Credentials", "url": "https://user:pass@example.invalid",
        "finding": "Embedded credentials"}),
     "AGGREGATOR_EVIDENCE_INVALID"),
    (lambda row: row["evidence"].__setitem__(0, {
        "title": "Whitespace", "url": " https://example.invalid",
        "finding": "Leading whitespace"}),
     "AGGREGATOR_EVIDENCE_INVALID"),
    (lambda row: row["evidence"].__setitem__(0, {
        "title": "Extra key", "url": "https://example.invalid",
        "finding": "Unexpected field", "claim": "untrusted"}),
     "AGGREGATOR_EVIDENCE_INVALID"),
    (lambda row: row.__setitem__("evidence", []), "AGGREGATOR_EVIDENCE_INVALID"),
])
def test_assessment_rejects_stealth_mutations_and_malformed_evidence(mutation, expected):
    record = copy.deepcopy(_load_provider("google_jobs"))
    mutation(record)

    with pytest.raises(ValueError, match=expected):
        validate_provider_assessment(record)


def test_validated_assessment_is_a_defensive_copy():
    original = copy.deepcopy(_load_provider("google_jobs"))
    snapshot = copy.deepcopy(original)
    validated = validate_provider_assessment(original)

    validated["adapter"]["enabled"] = True
    validated["capabilities"]["DISCOVERY"] = True
    validated["evidence"][0]["url"] = "http://mutated.invalid"

    assert original == snapshot
    assert original["adapter"]["enabled"] is False
    assert original["capabilities"]["DISCOVERY"] is False
    assert original["evidence"][0]["url"] == snapshot["evidence"][0]["url"]


def _policy(**overrides):
    policy = {
        "rate_limit_per_minute": 12,
        "request_timeout_seconds": 10,
        "max_retries": 2,
        "backoff_seconds": 30,
        "circumvention": {name: False for name in CIRCUMVENTION_MECHANISMS},
    }
    policy.update(overrides)
    return policy


def test_collection_transport_policy_accepts_bounded_guardrails_and_copies_input():
    policy = _policy()
    validated = validate_collection_transport_policy(policy)

    assert set(validated) == TRANSPORT_POLICY_KEYS
    assert validated["rate_limit_per_minute"] == 12
    assert validated["request_timeout_seconds"] == 10
    assert validated["max_retries"] == 2
    assert validated["backoff_seconds"] == 30
    assert set(validated["circumvention"]) == CIRCUMVENTION_MECHANISMS
    assert all(value is False for value in validated["circumvention"].values())
    validated["circumvention"]["stealth"] = True
    assert policy["circumvention"]["stealth"] is False


@pytest.mark.parametrize("bounds", [
    {"rate_limit_per_minute": 1, "request_timeout_seconds": 0.5,
     "max_retries": 0, "backoff_seconds": 0.1},
    {"rate_limit_per_minute": 60, "request_timeout_seconds": 60,
     "max_retries": 5, "backoff_seconds": 300},
])
def test_collection_transport_policy_accepts_bounded_edge_values(bounds):
    assert validate_collection_transport_policy(_policy(**bounds))["rate_limit_per_minute"] == (
        bounds["rate_limit_per_minute"])


@pytest.mark.parametrize("policy,expected", [
    (None, "AGGREGATOR_TRANSPORT_POLICY_INVALID"),
    ("policy", "AGGREGATOR_TRANSPORT_POLICY_INVALID"),
    ({key: value for key, value in _policy().items() if key != "max_retries"},
     "AGGREGATOR_TRANSPORT_POLICY_INVALID"),
    ({**_policy(), "proxy_url": "https://proxy.invalid"}, "AGGREGATOR_TRANSPORT_POLICY_INVALID"),
    (_policy(rate_limit_per_minute=0), "AGGREGATOR_RATE_LIMIT_INVALID"),
    (_policy(rate_limit_per_minute=61), "AGGREGATOR_RATE_LIMIT_INVALID"),
    (_policy(rate_limit_per_minute=True), "AGGREGATOR_RATE_LIMIT_INVALID"),
    (_policy(rate_limit_per_minute=1.5), "AGGREGATOR_RATE_LIMIT_INVALID"),
    (_policy(request_timeout_seconds=0), "AGGREGATOR_REQUEST_TIMEOUT_INVALID"),
    (_policy(request_timeout_seconds=-1), "AGGREGATOR_REQUEST_TIMEOUT_INVALID"),
    (_policy(request_timeout_seconds=61), "AGGREGATOR_REQUEST_TIMEOUT_INVALID"),
    (_policy(request_timeout_seconds=float("nan")), "AGGREGATOR_REQUEST_TIMEOUT_INVALID"),
    (_policy(request_timeout_seconds=float("inf")), "AGGREGATOR_REQUEST_TIMEOUT_INVALID"),
    (_policy(request_timeout_seconds=True), "AGGREGATOR_REQUEST_TIMEOUT_INVALID"),
    (_policy(max_retries=-1), "AGGREGATOR_RETRY_POLICY_INVALID"),
    (_policy(max_retries=6), "AGGREGATOR_RETRY_POLICY_INVALID"),
    (_policy(max_retries=True), "AGGREGATOR_RETRY_POLICY_INVALID"),
    (_policy(max_retries=1.5), "AGGREGATOR_RETRY_POLICY_INVALID"),
    (_policy(backoff_seconds=0), "AGGREGATOR_BACKOFF_INVALID"),
    (_policy(backoff_seconds=-1), "AGGREGATOR_BACKOFF_INVALID"),
    (_policy(backoff_seconds=301), "AGGREGATOR_BACKOFF_INVALID"),
    (_policy(backoff_seconds=float("nan")), "AGGREGATOR_BACKOFF_INVALID"),
    (_policy(backoff_seconds=True), "AGGREGATOR_BACKOFF_INVALID"),
    (_policy(circumvention={}), "AGGREGATOR_CIRCUMVENTION_FORBIDDEN"),
    (_policy(circumvention={
        **{name: False for name in CIRCUMVENTION_MECHANISMS}, "extra": False}),
     "AGGREGATOR_CIRCUMVENTION_FORBIDDEN"),
    (_policy(circumvention={
        **{name: False for name in CIRCUMVENTION_MECHANISMS}, "stealth": True}),
     "AGGREGATOR_CIRCUMVENTION_FORBIDDEN"),
    (_policy(circumvention={
        **{name: False for name in CIRCUMVENTION_MECHANISMS}, "captcha_solving": 1}),
     "AGGREGATOR_CIRCUMVENTION_FORBIDDEN"),
])
def test_collection_transport_policy_rejects_unbounded_or_circumvention_settings(policy, expected):
    with pytest.raises(ValueError, match=expected):
        validate_collection_transport_policy(policy)


@pytest.mark.parametrize("provider_id", ["google_jobs", "indeed", "linkedin", "ziprecruiter", "glassdoor"])
def test_offline_fixture_maps_every_assessed_provider_with_matching_provenance(provider_id):
    result = normalize_offline_fixture(_load_provider(provider_id),
                                       _fixture(provider_id=provider_id))

    assert result["provider_id"] == provider_id
    assert result["raw_provenance"]["provider_id"] == provider_id
    assert result["raw_provenance"]["assessment_classification"] == (
        PROVIDER_CLASSIFICATIONS[provider_id])
    assert result["canonical_job"]["canonical_job_id"].startswith(f"synthetic:{provider_id}:")
    assert validate_offline_fixture_result(result) == result


def test_offline_fixture_ignores_injected_identity_provenance_and_health_claims():
    fixture = _fixture(
        id="INJECTED-JOB-ID",
        company_id="INJECTED-COMPANY-ID",
        status="INJECTED-STATUS",
        source_health="HEALTHY-INJECTED",
        collection_state="COLLECTED-INJECTED",
        raw_provenance={"provider_collected": True, "raw_content_retained": True},
        attributes={"synthetic_fixture_only": False, "provider_collected": True},
    )
    result = normalize_offline_fixture(_load_provider("google_jobs"), fixture)
    serialized = json.dumps(result, sort_keys=True)

    assert result["source_health"] == "NOT_RUN"
    assert result["collection_state"] == "SYNTHETIC_FIXTURE_ONLY"
    assert result["canonical_job"]["company_id"] is None
    assert result["canonical_job"]["attributes"]["synthetic_fixture_only"] is True
    assert result["raw_provenance"]["provider_collected"] is False
    assert result["raw_provenance"]["raw_content_retained"] is False
    assert "INJECTED" not in serialized


@pytest.mark.parametrize("raw_payload,expected", [
    ({"title": "Synthetic", "company": "Example", "location": "Remote",
      "job_url": "https://jobs.example.invalid/42",
      "application_url": "https://careers.example.invalid/42",
      "metadata": float("nan")}, "AGGREGATOR_FIXTURE_PAYLOAD_INVALID"),
    ({"title": "Synthetic", "company": "Example", "location": "Remote",
      "job_url": "https://jobs.example.invalid/42",
      "application_url": "https://careers.example.invalid/42",
      "metadata": float("inf")}, "AGGREGATOR_FIXTURE_PAYLOAD_INVALID"),
    (_fixture(title="Synthetic\nInjected")["raw_payload"],
     "AGGREGATOR_FIXTURE_REQUIRED_FIELD_INVALID"),
    (_fixture(location="Remote\x00")["raw_payload"],
     "AGGREGATOR_FIXTURE_REQUIRED_FIELD_INVALID"),
    (_fixture(job_url=" https://jobs.example.invalid/42")["raw_payload"],
     "AGGREGATOR_FIXTURE_URL_INVALID"),
    (_fixture(job_url="https://jobs.example.invalid:99999/42")["raw_payload"],
     "AGGREGATOR_FIXTURE_URL_INVALID"),
    (_fixture(application_url=f"https://jobs.example.invalid/{'x' * 2000}")["raw_payload"],
     "AGGREGATOR_FIXTURE_URL_INVALID"),
])
def test_offline_fixture_rejects_non_json_control_or_oversized_field_values(raw_payload, expected):
    fixture = {"fixture_only": True, "provider_id": "google_jobs", "raw_payload": raw_payload}
    with pytest.raises(ValueError, match=expected):
        normalize_offline_fixture(_load_provider("google_jobs"), fixture)


def test_offline_fixture_rejects_circular_payload():
    raw = _fixture()["raw_payload"]
    cycle = []
    cycle.append(cycle)
    raw["cycle"] = cycle
    fixture = {"fixture_only": True, "provider_id": "google_jobs", "raw_payload": raw}

    with pytest.raises(ValueError, match="AGGREGATOR_FIXTURE_PAYLOAD_INVALID"):
        normalize_offline_fixture(_load_provider("google_jobs"), fixture)


@pytest.mark.parametrize("mutation,expected", [
    (lambda result: result.__setitem__("source_health", "HEALTHY"),
     "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result.__setitem__("collection_state", "COLLECTED"),
     "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result.__setitem__("raw_payload", {"secret": "raw"}),
     "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result["raw_provenance"].__setitem__("provider_collected", True),
     "AGGREGATOR_FIXTURE_PROVENANCE_INVALID"),
    (lambda result: result["raw_provenance"].__setitem__("raw_content_retained", True),
     "AGGREGATOR_FIXTURE_PROVENANCE_INVALID"),
    (lambda result: result["raw_provenance"].__setitem__("sha256", "not-a-digest"),
     "AGGREGATOR_FIXTURE_PROVENANCE_INVALID"),
    (lambda result: result["raw_provenance"].__setitem__("assessment_classification", "TRUSTED"),
     "AGGREGATOR_FIXTURE_PROVENANCE_INVALID"),
    (lambda result: result["raw_provenance"].__setitem__("provider_id", "indeed"),
     "AGGREGATOR_FIXTURE_PROVENANCE_INVALID"),
    (lambda result: result["canonical_job"]["attributes"].__setitem__(
        "synthetic_fixture_only", False), "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result["canonical_job"].__setitem__(
        "raw_payload", {"secret": "smuggled"}), "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result["canonical_job"].__setitem__(
        "description_text", "Injected description"), "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result["canonical_job"]["attributes"].__setitem__(
        "source_health", "HEALTHY"), "AGGREGATOR_FIXTURE_RESULT_INVALID"),
    (lambda result: result["canonical_job"].__setitem__("canonical_job_id", "spoofed"),
     "AGGREGATOR_FIXTURE_RESULT_INVALID"),
])
def test_fixture_result_validation_rejects_production_or_provenance_tampering(mutation, expected):
    result = normalize_offline_fixture(_load_provider("google_jobs"), _fixture())
    mutation(result)

    with pytest.raises(ValueError, match=expected):
        validate_offline_fixture_result(result)


@pytest.mark.parametrize("provider_id", ["google_jobs", "indeed", "linkedin", "ziprecruiter", "glassdoor"])
def test_default_source_registry_refuses_every_assessed_aggregator_provider(provider_id):
    class TripwireTransport:
        def __getattr__(self, name):
            raise AssertionError(f"transport unexpectedly accessed: {name}")

    assert provider_id not in DEFAULT_SOURCE_ADAPTER_REGISTRY.factories
    assert provider_id not in DEFAULT_SOURCE_ADAPTER_REGISTRY.providers()
    with pytest.raises(SourceError) as captured:
        source_adapter({
            "provider": provider_id,
            "tenant": "default",
            "enabled": True,
            "collection_strategy": "API",
            "rate_limit": 30,
            "request_timeout": 10,
        }, transport=TripwireTransport())
    assert str(captured.value) == "SOURCE_UNSUPPORTED"


@pytest.mark.parametrize("provider_id", sorted(ASSESSED_AGGREGATOR_PROVIDER_IDS))
def test_assessed_aggregators_are_reserved_from_extension_registration(provider_id):
    calls = []

    def factory(source, **kwargs):
        calls.append((dict(source), kwargs))
        return object()

    with pytest.raises(ValueError, match="SOURCE_ADAPTER_ID_RESERVED"):
        SourceAdapterRegistry([(provider_id, factory)])

    assert provider_id not in SourceAdapterRegistry().providers()
    assert calls == []


@pytest.mark.parametrize("provider_id", sorted(ASSESSED_AGGREGATOR_PROVIDER_IDS))
def test_assessed_aggregators_are_not_disableable_extension_declarations(provider_id):
    with pytest.raises(ValueError, match="SOURCE_ADAPTER_ID_RESERVED"):
        SourceAdapterRegistry(disabled=(provider_id,))


def test_unrelated_extension_registration_still_works_beside_reserved_aggregators():
    calls = []

    def factory(source, **kwargs):
        calls.append(dict(source))
        return object()

    registry = SourceAdapterRegistry([("fixture_extension", factory)])

    assert "fixture_extension" in registry.providers()
    assert registry.create({"provider": "fixture_extension", "tenant": "fixture"}) is not None
    assert calls == [{"provider": "fixture_extension", "tenant": "fixture"}]
