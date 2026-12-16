from dataclasses import replace

import pytest

from tools.verification.dependency_admission import (
    DependencyContract,
    DependencyKind,
    DependencyPin,
    DependencyState,
    EvaluationContext,
    FactState,
    MAX_CONTRACT_PINS,
    ProducerFact,
    ScopeIdentity,
    VerifierResult,
    evaluate_contract,
)


HASH = "a" * 64
OTHER_HASH = "b" * 64
SCOPE = ScopeIdentity("project-1", "run-1", "campaign-1")


def artifact_pin(**kwargs):
    return DependencyPin("artifact-1", DependencyKind.ARTIFACT, "task-1",
                         content_sha256=HASH, schema_id="schema-v1",
                         producer_actor_id="worker-1", **kwargs)


def verified_context(contract, pin=None, **overrides):
    pin = pin or contract.pins[0]
    fact = ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.SUCCEEDED,
                        evidence_id="receipt-1", content_sha256=HASH,
                        schema_id="schema-v1", producer_actor_id=pin.producer_actor_id,
                        scope=SCOPE)
    result = VerifierResult(pin.id, "verifier-ci", contract.fingerprint,
                            pin.producer_task_id, "receipt-1", HASH, "schema-v1", scope=SCOPE)
    return EvaluationContext(facts={pin.id: fact}, verifier_results={pin.id: result},
                             trusted_verifier_ids=frozenset({"verifier-ci"}),
                             scope=SCOPE, **overrides)


def test_empty_contract_is_ready_and_fingerprint_is_order_independent():
    assert evaluate_contract(DependencyContract()).state == DependencyState.READY
    first = DependencyContract((artifact_pin(),), SCOPE)
    second = DependencyContract((replace(artifact_pin(), depends_on=()),), SCOPE)
    assert first.fingerprint == second.fingerprint


def test_exact_pinned_producer_and_independent_evidence_are_ready():
    contract = DependencyContract((artifact_pin(),), SCOPE)
    outcome = evaluate_contract(contract, verified_context(contract))
    assert outcome.state == DependencyState.READY
    assert outcome.pins[0].state == DependencyState.READY
    assert outcome.pins[0].reason.startswith("producer and independent evidence")


def test_raw_string_fact_kind_is_rejected_after_scope_match():
    contract = DependencyContract((artifact_pin(),), SCOPE)
    context = verified_context(contract)
    fact = replace(context.facts["artifact-1"], kind="artifact")
    result = evaluate_contract(contract, replace(context, facts={"artifact-1": fact}))
    assert result.state == DependencyState.INVALID


@pytest.mark.parametrize("self_id", ["task-1", "worker-1"])
def test_verifier_cannot_match_producer_task_or_actor_id(self_id):
    contract = DependencyContract((artifact_pin(),), SCOPE)
    context = verified_context(contract)
    receipt = replace(context.verifier_results["artifact-1"], verifier_id=self_id)
    context = replace(context, verifier_results={"artifact-1": receipt},
                      trusted_verifier_ids=frozenset({"verifier-ci", self_id}))
    result = evaluate_contract(contract, context)
    assert result.state == DependencyState.INVALID


@pytest.mark.parametrize("kind,extra", [
    (DependencyKind.PRODUCER_TASK, {}),
    (DependencyKind.ARTIFACT, {"content_sha256": HASH}),
    (DependencyKind.SCHEMA, {"content_sha256": HASH, "schema_id": "schema-v1"}),
    (DependencyKind.SOURCE_COMMIT, {"source_ref": "c" * 40}),
    (DependencyKind.VALIDATION_EVIDENCE, {"content_sha256": HASH}),
    (DependencyKind.INPUT_CONTRACT, {"content_sha256": HASH}),
])
def test_all_required_dependency_kinds_have_a_verifiable_ready_path(kind, extra):
    pin = DependencyPin("pin", kind, "producer", producer_actor_id="worker", **extra)
    contract = DependencyContract((pin,), SCOPE)
    fact = ProducerFact("pin", kind, "producer", FactState.SUCCEEDED,
                        evidence_id="evidence", content_sha256=extra.get("content_sha256"),
                        schema_id=extra.get("schema_id"), source_ref=extra.get("source_ref"),
                        producer_actor_id="worker", scope=SCOPE)
    receipt = VerifierResult("pin", "verifier", contract.fingerprint, "producer", "evidence",
                             content_sha256=extra.get("content_sha256"),
                             schema_id=extra.get("schema_id"), source_ref=extra.get("source_ref"),
                             scope=SCOPE)
    context = EvaluationContext({"pin": fact}, {"pin": receipt}, frozenset({"verifier"}), SCOPE)
    assert evaluate_contract(contract, context).state == DependencyState.READY


def test_caller_evidence_without_trusted_independent_verifier_is_invalid():
    contract = DependencyContract((artifact_pin(),))
    context = verified_context(contract)
    context = replace(context, trusted_verifier_ids=frozenset())
    assert evaluate_contract(contract, context).state == DependencyState.INVALID


@pytest.mark.parametrize("change", ["stale_contract", "stale_producer", "wrong_schema", "wrong_hash", "wrong_ref"])
def test_changed_contract_producer_or_evidence_binding_conflicts(change):
    pin = replace(artifact_pin(), source_ref="c" * 40)
    contract = DependencyContract((pin,), SCOPE)
    context = verified_context(contract, pin)
    fact = context.facts[pin.id]
    receipt = context.verifier_results[pin.id]
    if change == "stale_contract":
        receipt = replace(receipt, contract_fingerprint="0" * 64)
    elif change == "stale_producer":
        receipt = replace(receipt, producer_task_id="task-old")
    elif change == "wrong_schema":
        receipt = replace(receipt, schema_id="schema-old")
    elif change == "wrong_hash":
        receipt = replace(receipt, content_sha256=OTHER_HASH)
    else:
        receipt = replace(receipt, source_ref="d" * 40)
    context = replace(context, verifier_results={pin.id: receipt})
    assert evaluate_contract(contract, context).state == DependencyState.CONFLICT


def test_cycle_and_orphan_are_not_ready():
    a = DependencyPin("a", DependencyKind.PRODUCER_TASK, "ta", depends_on=("b",), producer_actor_id="wa")
    b = DependencyPin("b", DependencyKind.PRODUCER_TASK, "tb", depends_on=("a",), producer_actor_id="wb")
    assert evaluate_contract(DependencyContract((a, b), SCOPE),
                             EvaluationContext(scope=SCOPE)).state == DependencyState.CYCLIC
    orphan = DependencyPin("a", DependencyKind.PRODUCER_TASK, "ta", depends_on=("missing",), producer_actor_id="wa")
    assert evaluate_contract(DependencyContract((orphan,), SCOPE),
                             EvaluationContext(scope=SCOPE)).state == DependencyState.PERMANENT


def test_pending_terminal_human_gated_and_invalid_hash_are_distinct():
    pin = DependencyPin("p", DependencyKind.PRODUCER_TASK, "task", producer_actor_id="worker")
    contract = DependencyContract((pin,), SCOPE)
    fact = ProducerFact("p", pin.kind, pin.producer_task_id, FactState.PENDING,
                        producer_actor_id="worker", scope=SCOPE)
    assert evaluate_contract(contract, EvaluationContext(facts={"p": fact}, scope=SCOPE)).state == DependencyState.PENDING
    terminal = replace(fact, state=FactState.TERMINAL)
    assert evaluate_contract(contract, EvaluationContext(facts={"p": terminal}, scope=SCOPE)).state == DependencyState.UPSTREAM_TERMINAL
    gated = DependencyContract((replace(pin, human_gated=True),), SCOPE)
    assert evaluate_contract(gated, EvaluationContext(scope=SCOPE)).state == DependencyState.INTERVENTION
    malformed = DependencyContract((replace(pin, content_sha256="not-a-hash"),), SCOPE)
    assert evaluate_contract(malformed).state == DependencyState.INVALID


def test_dependencies_propagate_upstream_terminal_independent_of_pin_order():
    parent = DependencyPin("z-parent", DependencyKind.PRODUCER_TASK, "task-z", producer_actor_id="wz")
    child = DependencyPin("a-child", DependencyKind.PRODUCER_TASK, "task-a",
                          depends_on=(parent.id,), producer_actor_id="wa")
    facts = {parent.id: ProducerFact(parent.id, parent.kind, parent.producer_task_id,
                                    FactState.FAILED, producer_actor_id="wz", scope=SCOPE)}
    result = evaluate_contract(DependencyContract((child, parent), SCOPE),
                               EvaluationContext(facts=facts, scope=SCOPE))
    assert result.state == DependencyState.UPSTREAM_TERMINAL
    assert result.pins[0].state == DependencyState.UPSTREAM_TERMINAL


def test_all_members_of_strongly_connected_components_and_their_children_are_blocked():
    a = DependencyPin("a", DependencyKind.PRODUCER_TASK, "ta", depends_on=("b",), producer_actor_id="wa")
    b = DependencyPin("b", DependencyKind.PRODUCER_TASK, "tb", depends_on=("c",), producer_actor_id="wb")
    c = DependencyPin("c", DependencyKind.PRODUCER_TASK, "tc", depends_on=("a",), producer_actor_id="wc")
    child = DependencyPin("z-child", DependencyKind.PRODUCER_TASK, "tz",
                          depends_on=("b",), producer_actor_id="wz")
    result = evaluate_contract(DependencyContract((a, b, c, child), SCOPE),
                               EvaluationContext(scope=SCOPE))
    assert {item.pin_id for item in result.pins if item.reason.startswith("dependency belongs") } == {"a", "b", "c"}
    assert next(item for item in result.pins if item.pin_id == "z-child").state == DependencyState.CYCLIC


def test_ready_child_result_is_independent_of_contract_pin_order():
    parent = DependencyPin("z-parent", DependencyKind.PRODUCER_TASK, "task-z", producer_actor_id="worker-z")
    child = DependencyPin("a-child", DependencyKind.PRODUCER_TASK, "task-a",
                          depends_on=(parent.id,), producer_actor_id="worker-a")
    pins = (parent, child)
    facts = {}
    receipts = {}
    for pin in pins:
        facts[pin.id] = ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.SUCCEEDED,
                                    evidence_id=f"e-{pin.id}", producer_actor_id=pin.producer_actor_id,
                                    scope=SCOPE)
        receipts[pin.id] = VerifierResult(pin.id, "reviewer", "", pin.producer_task_id,
                                          f"e-{pin.id}", scope=SCOPE)
    contract = DependencyContract(pins, SCOPE)
    receipts = {key: replace(value, contract_fingerprint=contract.fingerprint)
                for key, value in receipts.items()}
    context = EvaluationContext(facts, receipts, frozenset({"reviewer"}), SCOPE)
    forward = evaluate_contract(contract, context)
    reverse = evaluate_contract(DependencyContract(tuple(reversed(pins)), SCOPE),
                                replace(context, verifier_results={
                                    key: replace(value, contract_fingerprint=DependencyContract(tuple(reversed(pins)), SCOPE).fingerprint)
                                    for key, value in receipts.items()
                                }))
    assert forward.contract_fingerprint == reverse.contract_fingerprint
    assert forward.pins == reverse.pins
    assert forward.state == DependencyState.READY


def test_large_dependency_chain_is_evaluated_without_recursion():
    pins = tuple(DependencyPin(f"p{i:04}", DependencyKind.PRODUCER_TASK, f"t{i:04}",
                               depends_on=((f"p{i - 1:04}",) if i else ()),
                               producer_actor_id=f"worker-{i:04}") for i in range(1500))
    contract = DependencyContract(pins, SCOPE)
    facts = {pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.SUCCEEDED,
                                  evidence_id=f"e-{pin.id}", producer_actor_id=pin.producer_actor_id,
                                  scope=SCOPE) for pin in pins}
    receipts = {pin.id: VerifierResult(pin.id, "independent-reviewer", contract.fingerprint,
                                       pin.producer_task_id, f"e-{pin.id}", scope=SCOPE)
                for pin in pins}
    result = evaluate_contract(contract, EvaluationContext(facts, receipts,
                                      frozenset({"independent-reviewer"}), SCOPE))
    assert result.state == DependencyState.READY
    assert len(result.pins) == 1500


def test_graph_size_is_bounded_and_fails_closed():
    pins = tuple(DependencyPin(f"p{i}", DependencyKind.PRODUCER_TASK, f"task-{i}",
                               producer_actor_id=f"worker-{i}")
                 for i in range(MAX_CONTRACT_PINS + 1))
    assert evaluate_contract(DependencyContract(pins, SCOPE)).state == DependencyState.INVALID


@pytest.mark.parametrize("verified", [1, "true", None, False])
def test_verified_must_be_exact_bool_true(verified):
    contract = DependencyContract((artifact_pin(),), SCOPE)
    context = verified_context(contract)
    receipt = replace(context.verifier_results["artifact-1"], verified=verified)
    result = evaluate_contract(contract, replace(context, verifier_results={"artifact-1": receipt}))
    assert result.state == DependencyState.INVALID


def test_producer_cannot_self_verify_even_if_its_actor_is_allowlisted():
    contract = DependencyContract((artifact_pin(),), SCOPE)
    context = verified_context(contract)
    receipt = replace(context.verifier_results["artifact-1"], verifier_id="worker-1")
    context = replace(context, verifier_results={"artifact-1": receipt},
                      trusted_verifier_ids=frozenset({"verifier-ci", "worker-1"}))
    assert evaluate_contract(contract, context).state == DependencyState.INVALID


@pytest.mark.parametrize("field,value", [("producer_task_id", "different-task"),
                                          ("producer_actor_id", "different-worker")])
def test_fact_producer_identity_must_match_exact_immutable_pin(field, value):
    contract = DependencyContract((artifact_pin(),), SCOPE)
    context = verified_context(contract)
    fact = replace(context.facts["artifact-1"], **{field: value})
    result = evaluate_contract(contract, replace(context, facts={"artifact-1": fact}))
    assert result.state == DependencyState.CONFLICT


def test_contract_scope_is_fingerprinted_and_required_on_every_evidence_record():
    pin = artifact_pin()
    other_scope = ScopeIdentity("project-1", "run-1", "campaign-2")
    contract = DependencyContract((pin,), SCOPE)
    other_contract = DependencyContract((pin,), other_scope)
    assert contract.fingerprint != other_contract.fingerprint
    context = verified_context(contract)
    assert evaluate_contract(contract, replace(context, scope=other_scope)).state == DependencyState.INVALID
    receipt = replace(context.verifier_results[pin.id], scope=other_scope)
    assert evaluate_contract(contract, replace(context, verifier_results={pin.id: receipt})).state == DependencyState.CONFLICT
    fact = replace(context.facts[pin.id], scope=other_scope)
    assert evaluate_contract(contract, replace(context, facts={pin.id: fact})).state == DependencyState.CONFLICT


@pytest.mark.parametrize("bad_contract", [
    DependencyContract((DependencyPin(17, DependencyKind.PRODUCER_TASK, "task", producer_actor_id="worker"),), SCOPE),
    DependencyContract((DependencyPin([], DependencyKind.PRODUCER_TASK, "task", producer_actor_id="worker"),), SCOPE),
    DependencyContract((DependencyPin("p", DependencyKind.PRODUCER_TASK, "task",
                                      depends_on=([],), producer_actor_id="worker"),), SCOPE),
    DependencyContract((DependencyPin("p\ud800", DependencyKind.PRODUCER_TASK, "task",
                                      producer_actor_id="worker"),), SCOPE),
])
def test_malformed_mixed_unhashable_and_unicode_inputs_fail_closed(bad_contract):
    assert evaluate_contract(bad_contract).state == DependencyState.INVALID


def test_malformed_verifier_identity_and_scope_fail_closed():
    contract = DependencyContract((artifact_pin(),), SCOPE)
    context = verified_context(contract)
    receipt = replace(context.verifier_results["artifact-1"], verifier_id=[])
    assert evaluate_contract(contract, replace(context, verifier_results={"artifact-1": receipt})).state == DependencyState.INVALID
    assert evaluate_contract(contract, replace(context, trusted_verifier_ids=frozenset({"bad\ud800"}))).state == DependencyState.INVALID
    assert evaluate_contract(contract, replace(context, scope=None)).state == DependencyState.INVALID
