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
from tests.review_required_fixtures import assert_review_gate, assert_review_required_application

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
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    assert case["faults"]["posts"] == 0
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None
    assert case["store"].count("application_attempts") == 0
    profile = case["store"].profile(application["profile_id"])
    assert profile["email"] not in json.dumps(report)
    assert all(answer["text"] not in json.dumps(report)
               for answer in profile["answers"])
    assert profile["email"] not in str(report)


def test_native_evidence_reader_refuses_missing_duplicate_malformed_and_foreign_rows(
        native_application):
    case = native_application
    application, operation_id = run_native(
        case, "adapter-evidence-refusal-controls", submit=False)
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    store, application_id = case["store"], case["app_id"]
    attempt_id = attempt_id_for_request(application_id, operation_id)
    assert _raw_evidence_rows(store, application_id) == []
    assert store.count("application_attempts") == 0
    assert read_current_adapter_evidence(store, "foreign-application", attempt_id) is None
    assert read_current_adapter_evidence(store, application_id, "f" * 32) is None
    assert read_current_adapter_evidence(store, application_id, attempt_id) is None
    assert case["faults"]["posts"] == 0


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

    # Review-always: browser observation never starts, so no revision snapshot
    # or native evidence is produced.
    assert mutation_hook_ran is False
    assert revision_captures == []
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with case["store"].engine.connect() as connection:
        legacy = owned_ats_execution.read_native_reviews(
            connection, case["app_id"], [attempt_id])
    assert legacy == {}
    assert application["state"] == "REVIEW_REQUIRED"
    assert case["faults"]["posts"] == 0
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None


def test_native_receipt_refuses_observation_timestamp_before_started(native_application):
    case = native_application
    with patch.object(owned_ats_execution, "observation_time_utc",
                      return_value="2000-01-01T00:00:00+00:00") as observation_time:
        application, operation_id = run_native(
            case, "adapter-evidence-before-started", submit=False)

    observation_time.assert_not_called()
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with case["store"].engine.connect() as connection:
        legacy = owned_ats_execution.read_native_reviews(
            connection, case["app_id"], [attempt_id])
    assert legacy == {}
    assert application["state"] == "REVIEW_REQUIRED"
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
            claim_mutated = True
        return original_audit(store, connection, entity, action, payload)

    with patch.object(Store, "_audit", audit_with_wrong_worker_claim):
        application, operation_id = run_native(
            case, "adapter-evidence-wrong-worker-claim", submit=False)

    # No native review audit is written when review stops the run first.
    assert claim_mutated is False
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with case["store"].engine.connect() as connection:
        legacy = owned_ats_execution.read_native_reviews(
            connection, case["app_id"], [attempt_id])
    assert legacy == {}
    assert application["state"] == "REVIEW_REQUIRED"
    assert case["faults"]["posts"] == 0
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None


def test_native_evidence_reader_refuses_changed_loaded_adapter_revision(native_application):
    case = native_application
    application, operation_id = run_native(
        case, "adapter-evidence-changed-revision", submit=False)
    report = assert_review_required_application(
        application, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    with patch.object(GreenhouseApplicationAdapter, "analyze_page", _changed_analyze_page):
        assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert case["faults"]["posts"] == 0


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
    report = assert_review_required_application(
        dry_run, case["store"], case["app_id"], question_id="country",
        reason="ANSWER_REVIEW_REVIEW_REQUIRED")
    assert_review_gate(report, question_id="country")
    attempt_id = attempt_id_for_request(case["app_id"], operation_id)
    assert dry_run["state"] == "REVIEW_REQUIRED"
    assert case["faults"]["posts"] == 0
    assert _raw_evidence_rows(case["store"], case["app_id"]) == []
    assert read_current_adapter_evidence(case["store"], case["app_id"], attempt_id) is None
    with case["store"].engine.connect() as connection:
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        attempts = list(connection.execute(select(m.attempts).where(
            m.attempts.c.application_id == case["app_id"])).mappings())
    assert operation["state"] == "BLOCKED"
    assert operation["error"] == "REVIEW_REQUIRED"
    assert attempts == []
    assert case["store"].profile("fixture")["email"] not in json.dumps(report)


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
