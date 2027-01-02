"""Synthetic roundtrip and refusal controls for native adapter evidence."""
from copy import deepcopy
from uuid import uuid4
from unittest.mock import MagicMock, patch
import json

from sqlalchemy import delete, insert, select, update

from packages.persistence import models as m
from packages.persistence.store import Store, now
from services.applications.adapter_evidence_receipts import (
    ACTION,
    _FIELD_KEYS,
    _digest,
    _normalized_observation,
    _readback_implementation_revision,
    read_current_adapter_evidence,
)
from services.applications.adapters.greenhouse import GreenhouseApplicationAdapter
from services.applications.attempt_history import attempt_id_for_request
from services.applications import owned_ats_execution
from services.applications.owned_ats_execution import control_required_binding
from tests.integration.test_ashby_owned_dry_run_225 import (
    ashby_application,
    run_ashby_dry_run,
)
from tests.integration.test_owned_ats_execution import native_application, run_native


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


def _raw_evidence_rows(store, application_id):
    with store.engine.connect() as connection:
        return list(connection.execute(select(m.audit.c.id).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        )).scalars())


def test_native_observation_receipt_roundtrips_only_current_value_free_evidence(
        native_application):
    case = native_application
    application, operation_id = run_native(case, "adapter-evidence-current", submit=False)
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    reopened = Store(case["store"].url)
    try:
        receipt = read_current_adapter_evidence(reopened, case["app_id"], attempt_id)

        assert receipt is not None
        assert receipt["application_id"] == case["app_id"]
        assert receipt["job_id"] == application["job_id"]
        assert receipt["route_id"] == application["route_id"]
        assert receipt["profile_id"] == application["profile_id"]
        assert receipt["profile_version"] == application["profile_version"]
        assert receipt["document_version"] == application["document_version"]
        assert receipt["attempt_id"] == attempt_id
        assert receipt["request_id"] == operation_id
        assert isinstance(receipt["worker_claim_event_id"], str)
        assert receipt["worker_attempt_count"] == 1
        assert receipt["started_at_utc"] == receipt["attempt_started_at_utc"]
        assert receipt["worker_started_at_utc"] <= receipt["started_at_utc"]
        assert receipt["started_at_utc"] <= receipt["observed_at_utc"]
        assert receipt["observed_at_utc"].endswith("+00:00")
        assert receipt["provider"] == case["provider"]
        assert receipt["schema_version"] == 1
        assert len(receipt["adapter_revision_sha256"]) == 64
        assert len(receipt["template_sha256"]) == 64
        assert len(receipt["analysis_sha256"]) == 64
        assert len(receipt["preflight_fingerprint"]) == 64
        assert set(receipt["config"]) == {
            "adapter_provider", "route_provider", "tenant", "requisition",
            "questionnaire_revision", "template_version", "server_contract_sha256",
            "semantic_contract_version",
        }
        assert {field["field_key"] for field in receipt["observation"]["fields"]} == {
            "name", "email", "resume", "cover_letter", "country", "remote",
            "fixture_question",
        }
        assert all(set(field) == {
            "field_key", "tag", "input_type", "required", "sensitivity", "ambiguous",
        } for field in receipt["observation"]["fields"])
        with reopened.engine.connect() as connection:
            worker_claim = connection.execute(select(m.audit).where(
                m.audit.c.id == receipt["worker_claim_event_id"],
                m.audit.c.entity_id == operation_id,
                m.audit.c.action == "OPERATION_ATTEMPT_STARTED",
            )).mappings().one()
            application_started = connection.execute(select(m.audit).where(
                m.audit.c.id == receipt["started_event_id"],
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "APPLICATION_ATTEMPT_STARTED_V1",
            )).mappings().one()
            evidence_append = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == ACTION,
            )).mappings().one()
        assert worker_claim["payload"] == {"attempt_count": receipt["worker_attempt_count"]}
        assert worker_claim["timestamp"] == receipt["worker_started_at_utc"]
        assert application_started["timestamp"] == receipt["started_at_utc"]
        assert evidence_append["timestamp"] >= receipt["observed_at_utc"]
        serialized = json.dumps(receipt, sort_keys=True)
        profile = reopened.profile(application["profile_id"], application["profile_version"])
        assert profile["name"] not in serialized
        assert profile["email"] not in serialized
        assert case["faults"]["posts"] == 0
    finally:
        reopened.engine.dispose()


def test_native_evidence_reader_refuses_missing_duplicate_malformed_and_foreign_rows(
        native_application):
    case = native_application
    _, operation_id = run_native(case, "adapter-evidence-refusal-controls", submit=False)
    store, application_id = case["store"], case["app_id"]
    attempt_id = attempt_id_for_request(application_id, operation_id)
    with store.engine.connect() as connection:
        original = dict(connection.execute(select(m.audit).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        )).mappings().one())
    receipt = deepcopy(original["payload"])

    assert read_current_adapter_evidence(store, "foreign-application", attempt_id) is None
    assert read_current_adapter_evidence(store, application_id, "f" * 32) is None

    duplicate_id = uuid4().hex
    with store.engine.begin() as connection:
        connection.execute(insert(m.audit).values(
            id=duplicate_id, entity_id=application_id, action=ACTION,
            payload=receipt, timestamp=now(),
        ))
    assert read_current_adapter_evidence(store, application_id, attempt_id) is None
    with store.engine.begin() as connection:
        connection.execute(delete(m.audit).where(m.audit.c.id == duplicate_id))

    malformed = deepcopy(receipt)
    malformed["analysis_sha256"] = "not-a-sha256"
    with store.engine.begin() as connection:
        connection.execute(update(m.audit).where(m.audit.c.id == original["id"])
                           .values(payload=malformed))
    assert read_current_adapter_evidence(store, application_id, attempt_id) is None

    foreign_scope = deepcopy(receipt)
    foreign_scope["job_id"] = "another-job"
    foreign_scope["receipt_sha256"] = _digest({
        key: value for key, value in foreign_scope.items() if key != "receipt_sha256"
    })
    with store.engine.begin() as connection:
        connection.execute(update(m.audit).where(m.audit.c.id == original["id"])
                           .values(payload=foreign_scope))
    assert read_current_adapter_evidence(store, application_id, attempt_id) is None

    with store.engine.begin() as connection:
        connection.execute(delete(m.audit).where(m.audit.c.id == original["id"]))
    assert read_current_adapter_evidence(store, application_id, attempt_id) is None


def _changed_analyze_page(self, page, *, check=None):
    return {"status": "PASS", "fields": []}


def _same_context_changed_code(function):
    constants = list(function.__code__.co_consts)
    assert constants and isinstance(constants[0], str)
    constants[0] = "fixture-only fingerprint change"
    code = function.__code__.replace(co_consts=tuple(constants))
    changed = function.__class__(
        code, function.__globals__, function.__name__, function.__defaults__,
        function.__closure__,
    )
    changed.__qualname__ = function.__qualname__
    changed.__kwdefaults__ = function.__kwdefaults__
    changed.__annotations__ = function.__annotations__
    return changed


def test_native_source_mutation_between_snapshots_preserves_legacy_review(native_application):
    case = native_application
    original_revision = owned_ats_execution._implementation_revision
    original_time = owned_ats_execution.observation_time_utc
    revision_captures = []
    mutation_patch = None
    mutation_hook_ran = False

    def capture_revision(provider, adapter):
        revision = original_revision(provider, adapter)
        revision_captures.append(revision)
        return revision

    def mutate_after_observation():
        nonlocal mutation_patch, mutation_hook_ran
        assert len(revision_captures) == 1
        changed = _same_context_changed_code(GreenhouseApplicationAdapter.analyze_page)
        mutation_patch = patch.object(GreenhouseApplicationAdapter, "analyze_page", changed)
        mutation_patch.start()
        mutation_hook_ran = True
        return original_time()

    try:
        with (patch.object(owned_ats_execution, "_implementation_revision", capture_revision),
              patch.object(owned_ats_execution, "observation_time_utc", mutate_after_observation)):
            application, operation_id = run_native(
                case, "adapter-evidence-source-mutation", submit=False)
    finally:
        if mutation_patch is not None:
            mutation_patch.stop()

    assert mutation_hook_ran is True
    assert len(revision_captures) == 2
    assert all(isinstance(revision, str) and len(revision) == 64
               for revision in revision_captures)
    assert revision_captures[0] != revision_captures[1]

    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with case["store"].engine.connect() as connection:
        legacy = owned_ats_execution.read_native_reviews(
            connection, case["app_id"], [attempt_id])
    assert attempt_id in legacy
    assert application["state"] == "DRY_RUN_COMPLETE"
    assert case["faults"]["posts"] == 0
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None


def test_native_receipt_refuses_observation_timestamp_before_started(native_application):
    case = native_application
    with patch.object(owned_ats_execution, "observation_time_utc",
                      return_value="2000-01-01T00:00:00+00:00"):
        application, operation_id = run_native(
            case, "adapter-evidence-before-started", submit=False)

    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with case["store"].engine.connect() as connection:
        legacy = owned_ats_execution.read_native_reviews(
            connection, case["app_id"], [attempt_id])
    assert attempt_id in legacy
    assert application["state"] == "DRY_RUN_COMPLETE"
    assert case["faults"]["posts"] == 0
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None


def test_native_receipt_refuses_wrong_worker_attempt_claim(native_application):
    case = native_application
    original_audit = Store._audit
    claim_mutated = False

    def audit_with_wrong_worker_claim(store, connection, entity, action, payload):
        nonlocal claim_mutated
        if (store.url == case["store"].url and entity == case["app_id"]
                and action == owned_ats_execution._REVIEW_ACTION and not claim_mutated):
            request_id = payload.get("request_id") if isinstance(payload, dict) else None
            assert isinstance(request_id, str)
            operation_id = connection.execute(select(m.operations.c.id).where(
                m.operations.c.id == request_id,
                m.operations.c.entity_id == case["app_id"],
                m.operations.c.kind == "APPLY_MOCK",
                m.operations.c.state == "RUNNING",
            )).scalar_one()
            claim = connection.execute(select(m.audit).where(
                m.audit.c.entity_id == operation_id,
                m.audit.c.action == "OPERATION_ATTEMPT_STARTED",
            )).mappings().one()
            connection.execute(update(m.audit).where(m.audit.c.id == claim["id"]).values(
                payload={"attempt_count": claim["payload"]["attempt_count"] + 1}))
            claim_mutated = True
        return original_audit(store, connection, entity, action, payload)

    with patch.object(Store, "_audit", audit_with_wrong_worker_claim):
        application, operation_id = run_native(
            case, "adapter-evidence-wrong-worker-claim", submit=False)

    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with case["store"].engine.connect() as connection:
        legacy = owned_ats_execution.read_native_reviews(
            connection, case["app_id"], [attempt_id])
    assert attempt_id in legacy
    assert application["state"] == "DRY_RUN_COMPLETE"
    assert case["faults"]["posts"] == 0
    assert claim_mutated is True
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None


def test_native_evidence_reader_refuses_changed_loaded_adapter_revision(native_application):
    case = native_application
    _, operation_id = run_native(case, "adapter-evidence-changed-revision", submit=False)
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)

    with patch.object(GreenhouseApplicationAdapter, "analyze_page", _changed_analyze_page):
        assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None


def test_revision_capture_refuses_unsupported_observer_callable():
    adapter = owned_ats_execution._adapter({"provider": "greenhouse"})
    valid_revision = _readback_implementation_revision("greenhouse", adapter)
    assert len(valid_revision) == 64
    with patch.object(owned_ats_execution, "_observe", MagicMock()):
        try:
            _readback_implementation_revision("greenhouse", adapter)
        except ValueError as error:
            assert str(error) == "ADAPTER_EVIDENCE_REVISION_UNAVAILABLE"
        else:
            raise AssertionError("unsupported observer callable received a revision")


def test_ashby_native_observation_receipt_roundtrips_current_dry_run(ashby_application):
    case = ashby_application
    dry_run, operation_id = run_ashby_dry_run(case, "ashby-adapter-evidence-current")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    assert dry_run["state"] == "DRY_RUN_COMPLETE"
    assert case["faults"]["posts"] == 0

    reopened = Store(case["store"].url)
    try:
        receipt = read_current_adapter_evidence(reopened, case["app_id"], attempt_id)
        assert receipt is not None
        application = reopened.application(case["app_id"])
        with reopened.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
                m.routes.c.job_id == application["job_id"],
            )).mappings().one())
            documents = [dict(row) for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == case["app_id"],
                m.documents.c.version == application["document_version"],
                m.documents.c.profile_version == application["profile_version"],
            ).order_by(m.documents.c.kind, m.documents.c.id)).mappings()]
            worker_claim = dict(connection.execute(select(m.audit).where(
                m.audit.c.id == receipt["worker_claim_event_id"],
                m.audit.c.entity_id == operation_id,
                m.audit.c.action == "OPERATION_ATTEMPT_STARTED",
            )).mappings().one())
            application_started = dict(connection.execute(select(m.audit).where(
                m.audit.c.id == receipt["started_event_id"],
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "APPLICATION_ATTEMPT_STARTED_V1",
            )).mappings().one())
            evidence_rows = list(connection.execute(select(m.audit).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == ACTION,
            )).mappings())
            legacy_review = connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == case["app_id"],
                m.audit.c.action == "OWNED_ATS_EXECUTION_REVIEWED",
            )).mappings().one()["payload"]
            operation = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
                m.operations.c.entity_id == case["app_id"],
                m.operations.c.kind == "APPLY_MOCK",
            )).mappings().one()
            attempt = connection.execute(select(m.attempts).where(
                m.attempts.c.id == attempt_id,
                m.attempts.c.application_id == case["app_id"],
            )).mappings().one()

        assert len(evidence_rows) == 1
        assert evidence_rows[0]["payload"] == receipt
        assert receipt["application_id"] == case["app_id"] == application["id"]
        assert receipt["job_id"] == application["job_id"]
        assert receipt["route_id"] == application["route_id"] == route["id"]
        assert receipt["route_sha256"] == _digest(route)
        assert owned_ats_execution.native_route(route, case["origin"]) == {
            "provider": "ashby", "requisition": "B",
            "path": "/ats/native/ashby/B",
        }
        assert receipt["profile_id"] == application["profile_id"]
        assert receipt["profile_version"] == application["profile_version"]
        assert receipt["document_version"] == application["document_version"]
        assert receipt["documents"] == [{
            "id": row["id"], "kind": row["kind"],
            "profile_version": row["profile_version"], "version": row["version"],
            "sha256": row["sha256"],
        } for row in documents]
        assert receipt["attempt_id"] == attempt_id
        assert receipt["request_id"] == operation_id
        assert receipt["provider"] == "ashby"
        assert receipt["config"]["adapter_provider"] == "ashby"
        assert receipt["config"]["requisition"] == "B"
        assert operation["state"] == "COMPLETED"
        assert attempt["state"] == "DRY_RUN_COMPLETE"
        assert receipt["worker_attempt_count"] == operation["attempt_count"] == 1
        assert worker_claim["payload"] == {"attempt_count": receipt["worker_attempt_count"]}
        assert worker_claim["timestamp"] == receipt["worker_started_at_utc"]
        assert application_started["timestamp"] == receipt["started_at_utc"]
        assert receipt["attempt_started_at_utc"] == receipt["started_at_utc"]
        assert (receipt["worker_started_at_utc"] <= receipt["started_at_utc"]
                <= receipt["observed_at_utc"] <= evidence_rows[0]["timestamp"])
        assert len(receipt["implementation_revision_sha256"]) == 64
        assert len(receipt["adapter_revision_sha256"]) == 64
        assert legacy_review["submit"] is False
        assert legacy_review["contract"]["provider"] == "ashby"
        assert legacy_review["request_id"] == operation_id
        assert case["faults"]["posts"] == 0
    finally:
        reopened.engine.dispose()


def _synthetic_fields():
    return [{"name": name, "tag": "input", "input_type": "text",
             "sensitivity": "STANDARD", "ambiguous": False}
            for name in sorted(_FIELD_KEYS)]


def _synthetic_controls(**overrides):
    controls = [{"name": name, "required": True, "disabled": False}
                for name in sorted(_FIELD_KEYS)]
    for name, changes in overrides.items():
        for control in controls:
            if control["name"] == name:
                control.update(changes)
    return controls


def test_control_binding_accepts_exact_required_enabled_controls():
    binding = control_required_binding(_synthetic_fields(), _synthetic_controls())
    assert binding == {name: True for name in _FIELD_KEYS}


def test_control_binding_refuses_missing_control_for_a_field():
    controls = [c for c in _synthetic_controls() if c["name"] != "email"]
    controls.append({"name": "other", "required": True, "disabled": False})
    assert control_required_binding(_synthetic_fields(), controls) is None


def test_control_binding_refuses_ambiguous_duplicate_control_names():
    controls = _synthetic_controls()
    controls[0] = dict(controls[1])  # two controls named the same; one field unbound
    assert control_required_binding(_synthetic_fields(), controls) is None


def test_control_binding_refuses_duplicate_field_names():
    fields = _synthetic_fields()
    fields[1] = dict(fields[0])
    assert control_required_binding(fields, _synthetic_controls()) is None


def test_control_binding_refuses_extra_unbound_control():
    controls = _synthetic_controls() + [{"name": "", "required": True, "disabled": False}]
    assert control_required_binding(_synthetic_fields(), controls) is None


def test_control_binding_refuses_drifting_required_or_disabled_state():
    for changes in ({"required": False}, {"required": None}, {"disabled": True},
                    {"disabled": None}):
        controls = _synthetic_controls(email=changes)
        assert control_required_binding(_synthetic_fields(), controls) is None, changes


def test_normalized_observation_requires_bound_required_flag():
    analysis = {"status": "PASS", "fields": _synthetic_fields()}
    binding = control_required_binding(_synthetic_fields(), _synthetic_controls())
    rows = _normalized_observation("ashby", analysis, binding)["fields"]
    assert all(row["required"] is True for row in rows)
    for missing in (None, {}, {k: v for k, v in binding.items() if k != "email"},
                    {**binding, "email": False}, {**binding, "email": "yes"}):
        try:
            _normalized_observation("ashby", analysis, missing)
        except ValueError as error:
            assert str(error) == "ADAPTER_EVIDENCE_OBSERVATION_UNAVAILABLE"
        else:
            raise AssertionError(f"binding {missing!r} was accepted")


def test_normalized_observation_refuses_analysis_without_required_flag_alone():
    # The analysis fields carry no required flag; a binding is the only source.
    analysis = {"status": "PASS", "fields": _synthetic_fields()}
    assert all("required" not in field for field in analysis["fields"])
    try:
        _normalized_observation("lever", analysis, None)
    except ValueError:
        return
    raise AssertionError("receipt accepted an analysis without a bound required flag")
