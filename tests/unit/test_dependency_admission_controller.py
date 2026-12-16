from dataclasses import dataclass, replace
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from tools.verification.dependency_admission import (
    DependencyContract,
    DependencyKind,
    DependencyPin,
    EvaluationContext,
    FactState,
    ProducerFact,
    ScopeIdentity,
    VerifierResult,
)
from tools.verification.dependency_admission_controller import (
    Gates,
    DeliveryContext,
    RemediationRule,
    RemediationMaterializationHold,
    Registration,
    SettledFailureReceipt,
    VerifiedWorkerDoneWake,
    reconcile_once,
    run_worker_done_wake_pass,
    selector_eligible_issue_numbers,
)
from tools.verification import project_ready_queue as queue_module
from tools.verification.dependency_admission_store import Conflict
from tools.verification.dependency_admission_store import DependencyAdmissionStore
from tools.verification.dependency_admission_orca import (
    LaunchSettings, Placement, RetainedWorkerFailure,
)


SCOPE = ScopeIdentity("project-1", "run_abcdef", "campaign-1")
CFP = "a" * 64
PFP = "b" * 64


@dataclass
class Intent:
    intent_id: str
    task_id: str
    run_id: str
    campaign_id: str
    contract_fingerprint: str
    campaign_fingerprint: str
    version: int = 1
    state: str = "PENDING"
    attempt_id: str | None = None
    dispatch_id: str | None = None
    retry_limit: int = 0
    retry_count: int = 0
    next_attempt_at: float | None = None
    retry_of_dispatch_id: str | None = None


class FakeStore:
    def __init__(self):
        self.intents = {}
        self.calls = []
        self.fail_claim = False
        self.fail_retry_authorization = False

    def get_intent(self, intent_id):
        if intent_id not in self.intents:
            raise KeyError(intent_id)
        return self.intents[intent_id]

    def admit_intent(self, **kwargs):
        self.calls.append(("admit", kwargs))
        intent = self.intents.get(kwargs["intent_id"])
        if intent is None:
            intent = Intent(**{key: kwargs[key] for key in (
                "intent_id", "task_id", "run_id", "campaign_id",
                "contract_fingerprint", "campaign_fingerprint")},
                retry_limit=kwargs.get("retry_limit", 0))
            self.intents[intent.intent_id] = intent
        return intent

    def claim_delivery(self, intent_id, *, expected_version, attempt_id):
        self.calls.append(("claim", intent_id, expected_version, attempt_id))
        if self.fail_claim:
            raise Conflict("CAS conflict")
        intent = self.intents[intent_id]
        intent.state = "CLAIMED"
        intent.version += 1
        intent.attempt_id = attempt_id
        intent.dispatch_id = None
        return intent

    def authorize_failed_retry(self, intent_id, *, expected_version, attempt_id,
                               failed_dispatch_id, authenticated_settled_failure_ref,
                               verified_prerequisite_ref):
        self.calls.append(("authorize_retry", intent_id, expected_version, attempt_id,
                           failed_dispatch_id, authenticated_settled_failure_ref,
                           verified_prerequisite_ref))
        if self.fail_retry_authorization:
            raise Conflict("retry authorization CAS conflict")
        intent = self.intents[intent_id]
        if (intent.version != expected_version or intent.attempt_id != attempt_id
                or intent.dispatch_id != failed_dispatch_id or intent.state != "FAILED"):
            raise Conflict("intent is not the exact failed attempt")
        if intent.retry_count >= intent.retry_limit:
            raise Conflict("retry bound exhausted")
        intent.version += 1
        intent.state = "PENDING"
        intent.retry_count += 1
        intent.retry_of_dispatch_id = failed_dispatch_id
        intent.next_attempt_at = None
        return intent

    def record_worker_result(self, intent_id, *, attempt_id, dispatch_id, result, outcome):
        intent = self.intents[intent_id]
        if (intent.attempt_id != attempt_id or intent.dispatch_id != dispatch_id
                or result != "FAILED" or intent.state not in {"CLAIMED", "DISPATCHED", "UNKNOWN"}):
            raise Conflict("worker result is not bound to the current attempt")
        self.record_event(
            intent_id, attempt_id=attempt_id, event_id=f"result:{attempt_id}:{dispatch_id}",
            event_type="WORKER_RESULT",
            payload={"dispatch_id": dispatch_id, "result": result, "outcome": outcome})
        intent.state = "FAILED"
        intent.version += 1
        return intent

    def add_failed_result(self, intent_id, attempt_id, dispatch_id):
        self.record_event(
            intent_id, attempt_id=attempt_id, event_id=f"result:{attempt_id}:{dispatch_id}",
            event_type="WORKER_RESULT",
            payload={"dispatch_id": dispatch_id, "result": "FAILED", "outcome": "settled"})

    def create_remediation(self, **kwargs):
        self.calls.append(("remediation", kwargs))
        existing = kwargs["intent_id"] in self.intents
        return self.admit_intent(
            intent_id=kwargs["intent_id"], task_id=kwargs["task_id"],
            run_id=kwargs["run_id"], campaign_id=kwargs["campaign_id"],
            contract_fingerprint=kwargs["contract_fingerprint"],
            campaign_fingerprint=kwargs["campaign_fingerprint"],
            retry_limit=kwargs["retry_limit"], expected_version=0,
        ), not existing

    def record_event(self, intent_id, *, attempt_id, event_id, event_type, payload):
        intent = self.get_intent(intent_id)
        events = getattr(intent, "events", {})
        old = events.get(event_id)
        if old is not None:
            assert old == (event_type, payload)
            return False
        events[event_id] = (event_type, payload)
        intent.events = events
        return True

    def events(self, intent_id, *, attempt_id=None):
        intent = self.get_intent(intent_id)
        return [{"event_id": event_id, "attempt_id": intent.attempt_id or "attempt-active",
                 "event_type": event_type, "payload": payload, "created_at": index}
                for index, (event_id, (event_type, payload))
                in enumerate(getattr(intent, "events", {}).items())]


def registration(issue=41, task="task_abcdef", contract=None, retry_limit=0):
    return Registration(issue, task, "registered-agent", "worker-agent",
                        contract or DependencyContract(), PFP,
                        LaunchSettings("codex-gpt-6-luna-medium"),
                        Placement.existing("id:workspace-approved"), retry_limit)


def materialized_registration(issue=42, task="task_producer", contract=None):
    # Trusted plan identity, with no worker assignment before the first start.
    contract = contract or DependencyContract((), SCOPE)
    return replace(registration(issue, task, contract), actor_id="producer", sender_handle=None)


def verified_context(contract):
    facts = {}
    receipts = {}
    for pin in contract.pins:
        fact = ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.SUCCEEDED,
                            evidence_id=f"evidence-{pin.id}", content_sha256=pin.content_sha256,
                            schema_id=pin.schema_id, source_ref=pin.source_ref,
                            producer_actor_id=pin.producer_actor_id, scope=SCOPE)
        facts[pin.id] = fact
        receipts[pin.id] = VerifierResult(
            pin.id, "trusted-verifier", contract.fingerprint, pin.producer_task_id,
            fact.evidence_id, pin.content_sha256, pin.schema_id, pin.source_ref,
            scope=SCOPE,
        )
    return EvaluationContext(facts, receipts, frozenset({"trusted-verifier"}), SCOPE)


def pending_context(contract):
    facts = {
        pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                             producer_actor_id=pin.producer_actor_id, scope=SCOPE)
        for pin in contract.pins
    }
    return EvaluationContext(facts, scope=SCOPE,
                             trusted_verifier_ids=frozenset({"trusted-verifier"}))


class FakeRuntime:
    def __init__(self, registrations, *, gate=None, evidence=None, outcome=None,
                 task_status="ready"):
        self.run_id = SCOPE.run_id
        self.scope = SCOPE
        self.coordinator_handle = f"run:{self.run_id}"
        self.trusted_verifier_ids = frozenset({"trusted-verifier"})
        self.store = FakeStore()
        self.transport = SimpleNamespace(list_tasks=lambda run: SimpleNamespace(
            run_id=run, legacy_read_only=False,
            tasks=tuple({"id": reg.task_id,
                         "status": (task_status.get(reg.task_id, "ready")
                                    if isinstance(task_status, dict) else task_status),
                         "dispatchId": None, "spec": "registered"}
                        for reg in registrations)))
        self._registrations = tuple(registrations)
        self._gate = gate or Gates(False, False, False, False, True, "native-ledger-v1")
        self._evidence = evidence
        self.evidence_by_task = {}
        self._outcome = outcome or SimpleNamespace(outcome="ready", dispatch_id="ctx_abcdef",
                                                   reason="ready")
        self.calls = []
        self.message_rows = ()
        self.delivery = None
        self.rules = ()
        self.settled_failure = None
        self.failure_readback_error = None
        self.materialization_result = None
        self.worker_done_wake = None
        self.task_readback = None
        self.transport.reconcile_task = self.reconcile_task

    def registrations(self, run_id):
        assert run_id == self.run_id
        return self._registrations

    def gates(self, run_id, task_id):
        self.calls.append(("gates", task_id))
        return self._gate

    def evidence(self, reg):
        self.calls.append(("evidence", reg.task_id))
        if reg.task_id in self.evidence_by_task:
            return self.evidence_by_task[reg.task_id]
        return self._evidence or verified_context(reg.contract)

    def launch(self, reg, attempt_id, *, retry_of=None):
        self.calls.append(("launch", reg.task_id, attempt_id, retry_of))
        return self._outcome

    def bind_launch(self, intent_id, attempt_id, outcome):
        self.calls.append(("bind", intent_id, attempt_id, outcome.dispatch_id))
        intent = self.store.get_intent(intent_id)
        intent.dispatch_id = outcome.dispatch_id
        intent.state = "CLAIMED"
        return SimpleNamespace(dispatch_id=outcome.dispatch_id)

    def reconcile_launch(self, intent_id, reg, attempt_id):
        self.calls.append(("reconcile", intent_id, attempt_id))
        # Absence is deliberately not interpreted as no effect.

    def settled_failure_receipt(self, run_id, task_id, dispatch_id):
        self.calls.append(("settled_failure_receipt", run_id, task_id, dispatch_id))
        if self.failure_readback_error is not None:
            raise self.failure_readback_error
        return self.settled_failure

    def report_messages(self, run_id):
        return self.message_rows

    def delivery_context(self, run_id, registrations, message):
        self.calls.append(("delivery_context", run_id, message))
        return self.delivery

    def persist_blocker(self, delivery, parsed):
        self.calls.append(("persist_blocker", parsed.identity.key, parsed.report.cls))

    def remediation_rules(self):
        return self.rules

    def materialize_remediation(self, rule, source_registration, unmet_pin):
        self.calls.append(("materialize_remediation", rule, source_registration.task_id, unmet_pin.pin_id))
        return self.materialization_result

    def reconcile_task(self, run_id, task_id):
        self.calls.append(("reconcile_task", run_id, task_id))
        return self.task_readback

    def verify_worker_done_wake(self, run_id, task_id, dispatch_id, message_id):
        self.calls.append(("verify_worker_done_wake", run_id, task_id, dispatch_id, message_id))
        return self.worker_done_wake


def seed_bound_attempt(store, reg, *, dispatch_id, attempt_id):
    from tools.verification.dependency_admission_controller import _identity

    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    admitted = store.admit_intent(
        intent_id=intent_id, task_id=reg.task_id, run_id=SCOPE.run_id,
        campaign_id=SCOPE.campaign_id, contract_fingerprint=reg.contract.fingerprint,
        campaign_fingerprint=reg.campaign_fingerprint, retry_limit=reg.retry_limit,
        expected_version=0)
    claimed = store.claim_delivery(intent_id, expected_version=admitted.version,
                                   attempt_id=attempt_id)
    store.bind_dispatch(
        intent_id, expected_version=claimed.version, attempt_id=attempt_id,
        actual_dispatch_id=dispatch_id, authenticated_receipt_ref=f"receipt-{dispatch_id}")
    return intent_id


def use_durable_binder(runtime, store):
    def bind_launch(intent_id, attempt_id, outcome):
        current = store.get_intent(intent_id)
        return store.bind_dispatch(
            intent_id, expected_version=current.version, attempt_id=attempt_id,
            actual_dispatch_id=outcome.dispatch_id,
            authenticated_receipt_ref=f"receipt-{outcome.dispatch_id}")

    runtime.bind_launch = bind_launch


def test_ready_selected_task_claims_before_start_and_binds_actual_receipt():
    reg = registration()
    runtime = FakeRuntime([reg])
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset({reg.issue_number}))
    assert result.candidates[0].state == "DISPATCHED"
    names = [call[0] for call in runtime.store.calls]
    assert names == ["admit", "claim"]
    assert [call[0] for call in runtime.calls] == ["gates", "evidence", "launch", "bind"]
    assert runtime.store.calls[1][3] == result.candidates[0].attempt_id
    assert result.candidates[0].dispatch_id == "ctx_abcdef"


@pytest.mark.parametrize("gate", [
    Gates(True, False, False, False, True, "source"),
    Gates(False, True, False, False, True, "source"),
    Gates(False, False, True, False, True, "source"),
    Gates(False, False, False, True, True, "source"),
    Gates(False, False, False, False, False, "source"),
    Gates(False, False, False, False, True, ""),
])
def test_any_existing_hold_blocks_before_durable_claim_or_worker_call(gate):
    reg = registration()
    runtime = FakeRuntime([reg], gate=gate)
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset({reg.issue_number}))
    assert result.candidates[0].state == "HELD"
    assert runtime.store.calls == []
    assert not any(call[0] == "launch" for call in runtime.calls)


def test_failed_bound_dispatch_uses_current_proof_and_durable_retry_lineage_once():
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("retry-proof", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    reg = registration(43, "task_retry", DependencyContract((pin,), SCOPE))
    runtime = FakeRuntime([reg])
    runtime.evidence_by_task[reg.task_id] = verified_context(reg.contract)
    runtime.settled_failure = SettledFailureReceipt(
        SCOPE.run_id, reg.task_id, "ctx_failed123", "FAILED", "orca-settled-failure-receipt")
    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    runtime.store.intents[intent_id] = Intent(
        intent_id, reg.task_id, SCOPE.run_id, SCOPE.campaign_id,
        reg.contract.fingerprint, PFP, state="FAILED", attempt_id="attempt-first",
        dispatch_id="ctx_failed123", retry_limit=1)
    runtime.store.add_failed_result(intent_id, "attempt-first", "ctx_failed123")

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(reg.issue_number,))
    retry_calls = [call for call in runtime.store.calls if call[0] == "authorize_retry"]
    claims = [call for call in runtime.store.calls if call[0] == "claim"]
    launches = [call for call in runtime.calls if call[0] == "launch"]
    assert len(retry_calls) == len(claims) == len(launches) == 1
    assert retry_calls[0][4:6] == ("ctx_failed123", "orca-settled-failure-receipt")
    assert retry_calls[0][6] and len(retry_calls[0][6]) == 64
    assert claims[0][1] == intent_id
    assert launches[0][1] == reg.task_id and launches[0][3] == "ctx_failed123"
    assert result.candidates[0].state == "DISPATCHED"
    assert runtime.store.get_intent(intent_id).retry_count == 1


@pytest.mark.parametrize("receipt", [None, "mismatch"])
def test_failed_bound_dispatch_without_exact_settled_receipt_never_retries(receipt):
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("retry-proof-blocked", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    reg = registration(44, "task_retry_blocked", DependencyContract((pin,), SCOPE))
    runtime = FakeRuntime([reg])
    runtime.evidence_by_task[reg.task_id] = verified_context(reg.contract)
    runtime.settled_failure = (
        SettledFailureReceipt(SCOPE.run_id, reg.task_id, "ctx_other123", "FAILED", "wrong-receipt")
        if receipt == "mismatch" else None)
    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    runtime.store.intents[intent_id] = Intent(
        intent_id, reg.task_id, SCOPE.run_id, SCOPE.campaign_id,
        reg.contract.fingerprint, PFP, state="FAILED", attempt_id="attempt-first",
        dispatch_id="ctx_failed123", retry_limit=1)
    runtime.store.add_failed_result(intent_id, "attempt-first", "ctx_failed123")

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(reg.issue_number,))
    assert result.candidates[0].state == "FAILED"
    assert not any(call[0] == "authorize_retry" for call in runtime.store.calls)
    assert not any(call[0] == "claim" for call in runtime.store.calls)
    assert not any(call[0] == "launch" for call in runtime.calls)


def test_failed_bound_dispatch_with_empty_contract_cannot_retry():
    from tools.verification.dependency_admission_controller import _identity

    reg = registration(45, "task_retry_empty")
    runtime = FakeRuntime([reg])
    runtime.settled_failure = SettledFailureReceipt(
        SCOPE.run_id, reg.task_id, "ctx_failed123", "FAILED", "orca-settled-failure-receipt")
    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    runtime.store.intents[intent_id] = Intent(
        intent_id, reg.task_id, SCOPE.run_id, SCOPE.campaign_id,
        reg.contract.fingerprint, PFP, state="FAILED", attempt_id="attempt-first",
        dispatch_id="ctx_failed123", retry_limit=1)
    runtime.store.add_failed_result(intent_id, "attempt-first", "ctx_failed123")

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(reg.issue_number,))
    assert result.candidates[0].state == "HELD_RETRY_EVIDENCE"
    assert not any(call[0] == "authorize_retry" for call in runtime.store.calls)
    assert not any(call[0] == "claim" for call in runtime.store.calls)


def test_failed_dispatch_retry_requires_live_gates_and_retry_authorization_cas():
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("retry-gated-proof", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    reg = registration(46, "task_retry_gated", DependencyContract((pin,), SCOPE))
    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    for gate in (Gates(False, True, False, False, True, "native-hold"),
                 Gates(False, False, False, False, True, "clear")):
        runtime = FakeRuntime([reg], gate=gate)
        runtime.evidence_by_task[reg.task_id] = verified_context(reg.contract)
        runtime.settled_failure = SettledFailureReceipt(
            SCOPE.run_id, reg.task_id, "ctx_failed123", "FAILED", "orca-settled-failure-receipt")
        runtime.store.intents[intent_id] = Intent(
            intent_id, reg.task_id, SCOPE.run_id, SCOPE.campaign_id,
            reg.contract.fingerprint, PFP, state="FAILED", attempt_id="attempt-first",
            dispatch_id="ctx_failed123", retry_limit=1)
        runtime.store.add_failed_result(intent_id, "attempt-first", "ctx_failed123")
        if gate.clear:
            runtime.store.fail_retry_authorization = True
        reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                       eligible_issue_numbers=(reg.issue_number,))
        assert not any(call[0] == "claim" for call in runtime.store.calls)
        assert not any(call[0] == "launch" for call in runtime.calls)
        if gate.clear:
            assert any(call[0] == "authorize_retry" for call in runtime.store.calls)
        else:
            assert not any(call[0] == "authorize_retry" for call in runtime.store.calls)


def test_failed_bound_dispatch_retries_same_intent_through_durable_store(tmp_path):
    from tools.verification.dependency_admission_controller import _identity

    now = [1000.0]
    store = DependencyAdmissionStore(tmp_path / "failed-retry.sqlite3", clock=lambda: now[0])
    pin = DependencyPin("durable-retry-proof", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    reg = registration(47, "task_durable_retry", DependencyContract((pin,), SCOPE), retry_limit=1)
    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    admitted = store.admit_intent(
        intent_id=intent_id, task_id=reg.task_id, run_id=SCOPE.run_id,
        campaign_id=SCOPE.campaign_id, contract_fingerprint=reg.contract.fingerprint,
        campaign_fingerprint=PFP, retry_limit=1, expected_version=0,
    )
    first_claim = store.claim_delivery(intent_id, expected_version=admitted.version,
                                       attempt_id="attempt-first")
    store.bind_dispatch(
        intent_id, expected_version=first_claim.version, attempt_id=first_claim.attempt_id,
        actual_dispatch_id="ctx_failed123", authenticated_receipt_ref="orca-receipt-first")
    class DurableRuntime(FakeRuntime):
        def __init__(self):
            # Orca's complete task list reports failed with a null dispatchId;
            # exact task-scoped readback is supplied separately below.
            super().__init__([reg], task_status="failed")
            self.store = store
            self.evidence_by_task[reg.task_id] = verified_context(reg.contract)
            self.settled_failure = SettledFailureReceipt(
                SCOPE.run_id, reg.task_id, "ctx_failed123", "FAILED",
                "authenticated-settled-failure-ctx-123")

        def bind_launch(self, target_intent_id, attempt_id, outcome):
            intent = store.get_intent(target_intent_id)
            return store.bind_dispatch(
                target_intent_id, expected_version=intent.version, attempt_id=attempt_id,
                actual_dispatch_id=outcome.dispatch_id,
                authenticated_receipt_ref=f"orca-receipt-{outcome.dispatch_id}")

    runtime = DurableRuntime()
    first_pass = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                                eligible_issue_numbers=(reg.issue_number,))
    assert first_pass.candidates[0].state == "PENDING"  # durable backoff has not elapsed
    assert not any(call[0] == "launch" for call in runtime.calls)
    assert any(event["event_type"] == "WORKER_RESULT"
               and event["payload"].get("result") == "FAILED"
               and event["payload"].get("dispatch_id") == "ctx_failed123"
               for event in store.events(intent_id, attempt_id="attempt-first"))
    authorized = store.get_intent(intent_id)
    assert authorized.state == "PENDING"
    assert authorized.retry_of_dispatch_id == "ctx_failed123"
    assert authorized.attempt_id is None and authorized.dispatch_id is None

    # Backoff elapsed: the same durable intent can now be claimed and launched
    # with exact retry lineage; the first dispatch row remains immutable.
    now[0] = 1002.0
    # Simulate a controller restart: reopen the same durable ledger before the
    # retry pass, preserving the real failed dispatch and authorization rows.
    runtime.store = DependencyAdmissionStore(tmp_path / "failed-retry.sqlite3",
                                             clock=lambda: now[0])
    second_pass = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                                 eligible_issue_numbers=(reg.issue_number,))
    assert second_pass.candidates[0].state == "DISPATCHED"
    launch = next(call for call in runtime.calls if call[0] == "launch")
    assert launch[1] == reg.task_id and launch[3] == "ctx_failed123"
    current = store.get_intent(intent_id)
    assert current.retry_count == 1
    assert current.retry_of_dispatch_id == "ctx_failed123"
    assert current.dispatch_id == "ctx_abcdef"
    with sqlite3.connect(store.path) as connection:
        rows = connection.execute(
            "SELECT dispatch_id, attempt_id, authenticated_receipt_ref FROM dispatches "
            "WHERE intent_id=? ORDER BY created_at, dispatch_id", (intent_id,)).fetchall()
    assert rows[0] == ("ctx_failed123", "attempt-first", "orca-receipt-first")
    assert rows[1] == ("ctx_abcdef", current.attempt_id, "orca-receipt-ctx_abcdef")


@pytest.mark.parametrize("case", ["unbound", "wrong_scope", "no_proof", "held"])
def test_failed_task_with_null_task_list_dispatch_id_requires_exact_retry_authority(case):
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("failed-task-proof", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    reg = registration(48, "task_failed_null_dispatch",
                       DependencyContract((pin,), SCOPE), retry_limit=1)
    gate = Gates(False, True, False, False, True, "native-hold") if case == "held" else None
    runtime = FakeRuntime([reg], gate=gate, task_status="failed")
    runtime.settled_failure = SettledFailureReceipt(
        SCOPE.run_id, reg.task_id, "ctx_failed123", "FAILED", "exact-task-readback")
    intent_id = _identity("intent", SCOPE.run_id, reg.task_id,
                          SCOPE.campaign_id, reg.contract.fingerprint)
    if case != "unbound":
        runtime.store.intents[intent_id] = Intent(
            intent_id, "task_other" if case == "wrong_scope" else reg.task_id,
            SCOPE.run_id, SCOPE.campaign_id,
            reg.contract.fingerprint, PFP, state="FAILED", attempt_id="attempt-first",
            dispatch_id="ctx_failed123", retry_limit=1)
        if case != "wrong_scope":
            runtime.store.record_event(
                intent_id, attempt_id="attempt-first", event_id="failed-result",
                event_type="WORKER_RESULT",
                payload={"result": "FAILED", "dispatch_id": "ctx_failed123"})
    if case == "no_proof":
        runtime.evidence_by_task[reg.task_id] = pending_context(reg.contract)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(reg.issue_number,))
    assert runtime.transport.list_tasks(SCOPE.run_id).tasks[0]["dispatchId"] is None
    assert not any(call[0] == "launch" for call in runtime.calls)
    assert not any(call[0] == "claim" for call in runtime.store.calls)
    assert not any(call[0] == "authorize_retry" for call in runtime.store.calls)
    expected = {
        "unbound": "BLOCKED_FAILED_TASK",
        "wrong_scope": "BLOCKED_FAILED_TASK",
        "no_proof": "temporarily_pending",
        "held": "HELD",
    }[case]
    assert result.candidates[0].state == expected


def test_missing_producer_evidence_blocks_launch_but_unrelated_ready_item_proceeds():
    blocked_pin = DependencyPin("proof", DependencyKind.PRODUCER_TASK, "task_missing",
                                producer_actor_id="worker-missing")
    blocked = registration(41, "task_abcdef", DependencyContract((blocked_pin,), SCOPE))
    ready = registration(42, "task_ghijkl")
    runtime = FakeRuntime([blocked, ready], evidence=EvaluationContext(scope=SCOPE,
                                                                       trusted_verifier_ids=frozenset({"trusted-verifier"})))
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset({41, 42}))
    by_issue = {row.issue_number: row for row in result.candidates}
    assert by_issue[41].state == "permanent_orphaned"
    assert by_issue[42].state == "DISPATCHED"
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == ["task_ghijkl"]


def test_cas_conflict_never_starts_and_does_not_treat_readback_as_no_effect():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.store.fail_claim = True
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset({reg.issue_number}))
    assert result.candidates[0].reason == "claim CAS conflicted; no redispatch"
    assert not any(call[0] == "launch" for call in runtime.calls)


def test_unknown_launch_response_is_durable_hold_and_next_pass_does_not_redispatch():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.launch = lambda registration, attempt, *, retry_of=None: (_ for _ in ()).throw(TimeoutError())
    first = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                           eligible_issue_numbers=frozenset({reg.issue_number}))
    assert first.candidates[0].state == "UNKNOWN"
    assert runtime.store.get_intent(first.candidates[0].intent_id).state == "CLAIMED"
    second = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset({reg.issue_number}))
    assert second.candidates[0].state == "CLAIMED"
    assert any(call[0] == "reconcile" for call in runtime.calls)
    assert not any(call[0] == "launch" for call in runtime.calls)


def test_reports_are_resolved_by_attempt_context_not_worker_task_id():
    reg = registration()
    runtime = FakeRuntime([reg])
    forged = {"task_id": reg.task_id, "dispatch_id": "ctx_forged", "payload": "untrusted"}
    runtime.message_rows = (forged,)
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset())
    assert result.reports_ingested == 0
    assert any(call == ("delivery_context", runtime.run_id, forged) for call in runtime.calls)
    assert runtime.store.calls == []


def test_authenticated_report_path_is_parsed_and_only_approved_in_scope_remediation_is_deduped(tmp_path):
    from tools.verification.orca_blocker_report import Expected, read_report_file

    dependency = DependencyPin("dep-1", DependencyKind.PRODUCER_TASK, "task_producer",
                               producer_actor_id="producer")
    source = registration(41, "task_abcdef", DependencyContract((dependency,), SCOPE))
    target = registration(42, "task_ghijkl")
    runtime = FakeRuntime([source, target])
    # The configured CLI caller is not the trusted run-scoped coordinator mailbox.
    runtime.coordinator_handle = "coordinator-80"
    runtime.evidence_by_task[source.task_id] = pending_context(source.contract)
    report_root = tmp_path / "workspace"
    (report_root / "reports").mkdir(parents=True)
    document = {
        "schema": "mjobs.orca_blocker_report", "version": 1,
        "run_id": runtime.run_id, "task_id": source.task_id, "dispatch_id": "ctx_abcdef",
        "class": "temporary_missing_evidence", "missing_dependencies": ["dep-1"],
        "evidence_refs": [{"type": "sha256", "value": "a" * 64}],
        "recommended_action": "wait", "summary": "proof not ready",
    }
    (report_root / "reports" / "blocker.json").write_text(json.dumps(document), encoding="utf-8")
    row = {
        "id": "msg_123456789abc", "run_id": runtime.run_id, "sequence": 1,
        "type": "worker_done", "from_handle": source.sender_handle,
        "to_handle": f"run:{runtime.run_id}",
        "payload": json.dumps({"taskId": source.task_id, "dispatchId": "ctx_abcdef",
                               "outcome": "failed", "reportPath": "reports/blocker.json"}),
    }
    # Persist an active attempt in the fake store so the controller independently
    # checks run/task/attempt/dispatch linkage before accepting the report.
    from tools.verification.dependency_admission_controller import _identity

    source_intent_id = _identity("intent", runtime.run_id, source.task_id,
                                 SCOPE.campaign_id, source.contract.fingerprint)
    active = Intent(source_intent_id, source.task_id, runtime.run_id, SCOPE.campaign_id,
                    source.contract.fingerprint, PFP, state="CLAIMED",
                    attempt_id="attempt-active", dispatch_id="ctx_abcdef")
    runtime.store.intents[active.intent_id] = active
    runtime.delivery = DeliveryContext(
        source,
        Expected(runtime.run_id, source.task_id, "ctx_abcdef", source.sender_handle,
                 f"run:{runtime.run_id}", frozenset({"dep-1"})),
        report_root,
        active.intent_id,
        active.attempt_id,
    )
    later = dict(row, id="msg_123456789abd", sequence=9)
    wrong_receiver = dict(row, id="msg_123456789abe", sequence=10,
                          to_handle=runtime.coordinator_handle)
    retained = RetainedWorkerFailure(
        runtime.run_id, source.task_id, "ctx_abcdef", "msg_123456789abc",
        source.sender_handle, "reports/blocker.json", "2026-12-16T08:00:00Z")
    runtime.message_rows = (later, row, later, wrong_receiver)  # out-of-order, replay, wrong recipient
    runtime.rules = (RemediationRule("temporary_missing_evidence", "dep-1", 42, target.task_id),)
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(42, 41))
    assert result.reports_ingested == 2
    assert result.report_conflicts == 0
    assert not any(event["event_id"] == "orca-msg:run_abcdef:msg_123456789abe"
                   for event in runtime.store.events(active.intent_id))
    assert result.remediations_created == 1
    runtime.settled_failure = SettledFailureReceipt(
        runtime.run_id, source.task_id, "ctx_abcdef", "FAILED", "authenticated-failure")
    runtime.message_rows = (retained,)  # inbox aged out; retained evidence replays the same message
    replay = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(42, 41))
    assert replay.reports_ingested == 0
    assert replay.report_conflicts == 0
    assert replay.remediations_created == 0
    retained_context_calls = [call for call in runtime.calls
                              if call[0] == "delivery_context"
                              and isinstance(call[2], RetainedWorkerFailure)]
    assert len(retained_context_calls) == 1
    report_events = [event for event in runtime.store.events(active.intent_id)
                     if event["event_type"] == "ORCA_BLOCKER_REPORT"]
    assert len(report_events) == 2
    shared = next(event for event in report_events
                  if event["event_id"] == "orca-msg:run_abcdef:msg_123456789abc")
    assert "sequence" not in shared["payload"]
    assert shared["payload"]["transport"] == "report_path"
    assert len([call for call in runtime.store.calls if call[0] == "remediation"]) >= 3
    launches = [call for call in runtime.calls if call[0] == "launch"]
    assert len(launches) == 1 and launches[0][1] == target.task_id


@pytest.mark.parametrize("case", ["wrong_run", "wrong_task", "wrong_dispatch",
                                   "wrong_owner", "no_report_path", "wrong_attempt"])
def test_retained_worker_failure_requires_exact_authenticated_attempt(case, tmp_path):
    from tools.verification.dependency_admission_controller import _identity
    from tools.verification.orca_blocker_report import Expected

    pin = DependencyPin("retained-bound", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    source = registration(51, "task_retained", DependencyContract((pin,), SCOPE))
    runtime = FakeRuntime([source])
    report_root = tmp_path / "retained-boundary"
    (report_root / "reports").mkdir(parents=True)
    document = {
        "schema": "mjobs.orca_blocker_report", "version": 1,
        "run_id": runtime.run_id, "task_id": source.task_id, "dispatch_id": "ctx_retained",
        "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
        "evidence_refs": [], "recommended_action": "wait", "summary": "not yet available",
    }
    (report_root / "reports" / "blocker.json").write_text(json.dumps(document), encoding="utf-8")
    intent_id = _identity("intent", runtime.run_id, source.task_id,
                          SCOPE.campaign_id, source.contract.fingerprint)
    active = Intent(intent_id, source.task_id, runtime.run_id, SCOPE.campaign_id,
                    source.contract.fingerprint, PFP, state="CLAIMED",
                    attempt_id="attempt-retained", dispatch_id="ctx_retained")
    runtime.store.intents[intent_id] = active
    expected = Expected(runtime.run_id, source.task_id, "ctx_retained", source.sender_handle,
                        f"run:{runtime.run_id}", frozenset({pin.id}))
    runtime.delivery = DeliveryContext(source, expected, report_root, intent_id, "attempt-retained")
    receipt = RetainedWorkerFailure(
        runtime.run_id, source.task_id, "ctx_retained", "msg_123456789abd",
        source.sender_handle, "reports/blocker.json", "2026-12-16T08:00:00Z")
    if case == "wrong_run":
        receipt = RetainedWorkerFailure("run_wrong1", receipt.task_id, receipt.dispatch_id,
                                        receipt.message_id, receipt.reported_by,
                                        receipt.report_path, receipt.completed_at)
    elif case == "wrong_task":
        receipt = RetainedWorkerFailure(receipt.run_id, "task_wrong1", receipt.dispatch_id,
                                        receipt.message_id, receipt.reported_by,
                                        receipt.report_path, receipt.completed_at)
    elif case == "wrong_dispatch":
        receipt = RetainedWorkerFailure(receipt.run_id, receipt.task_id, "ctx_wrong123",
                                        receipt.message_id, receipt.reported_by,
                                        receipt.report_path, receipt.completed_at)
    elif case == "wrong_owner":
        receipt = RetainedWorkerFailure(receipt.run_id, receipt.task_id, receipt.dispatch_id,
                                        receipt.message_id, "other-worker",
                                        receipt.report_path, receipt.completed_at)
    elif case == "no_report_path":
        receipt = RetainedWorkerFailure(receipt.run_id, receipt.task_id, receipt.dispatch_id,
                                        receipt.message_id, receipt.reported_by, None,
                                        receipt.completed_at)
    elif case == "wrong_attempt":
        runtime.delivery = DeliveryContext(source, expected, report_root, intent_id, "attempt-old")
    runtime.message_rows = (receipt,)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset())
    assert result.reports_ingested == 0
    assert result.report_conflicts == 0
    assert runtime.store.events(intent_id) == []


def test_retained_only_report_replays_after_restart_for_exact_failed_attempt(tmp_path):
    from tools.verification.dependency_admission_controller import _identity
    from tools.verification.orca_blocker_report import Expected

    pin = DependencyPin("retained-restart", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    source = registration(52, "task_retainedrestart", DependencyContract((pin,), SCOPE))
    target = registration(53, "task_retained_target")
    path = tmp_path / "retained-only.sqlite3"
    store = DependencyAdmissionStore(path)
    intent_id = _identity("intent", SCOPE.run_id, source.task_id,
                          SCOPE.campaign_id, source.contract.fingerprint)
    admitted = store.admit_intent(
        intent_id=intent_id, task_id=source.task_id, run_id=SCOPE.run_id,
        campaign_id=SCOPE.campaign_id, contract_fingerprint=source.contract.fingerprint,
        campaign_fingerprint=PFP, retry_limit=0, expected_version=0)
    claimed = store.claim_delivery(intent_id, expected_version=admitted.version,
                                   attempt_id="attempt-retained-restart")
    store.bind_dispatch(intent_id, expected_version=claimed.version,
                        attempt_id=claimed.attempt_id, actual_dispatch_id="ctx_retained",
                        authenticated_receipt_ref="receipt-retained")
    runtime = FakeRuntime([source, target], task_status={source.task_id: "failed"})
    runtime.store = store
    runtime.settled_failure = SettledFailureReceipt(
        runtime.run_id, source.task_id, "ctx_retained", "FAILED", "authenticated-retained-failure")
    # First controller pass journals the authenticated completion itself; no
    # test-side store result injection is used to create FAILED state.
    first = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                           eligible_issue_numbers=(52,))
    assert first.candidates[0].state == "HELD_RETRY_AUTHORIZATION"
    failed = store.get_intent(intent_id)
    assert failed.state == "FAILED"
    assert any(event["event_type"] == "WORKER_RESULT"
               and event["payload"].get("result") == "FAILED"
               for event in store.events(intent_id, attempt_id="attempt-retained-restart"))

    restarted_store = DependencyAdmissionStore(path)
    runtime.store = restarted_store
    runtime.evidence_by_task[source.task_id] = pending_context(source.contract)
    report_root = tmp_path / "retained-restart-root"
    (report_root / "reports").mkdir(parents=True)
    document = {
        "schema": "mjobs.orca_blocker_report", "version": 1,
        "run_id": runtime.run_id, "task_id": source.task_id, "dispatch_id": "ctx_retained",
        "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
        "evidence_refs": [], "recommended_action": "wait", "summary": "prerequisite pending",
    }
    (report_root / "reports" / "failure.json").write_text(json.dumps(document), encoding="utf-8")
    expected = Expected(runtime.run_id, source.task_id, "ctx_retained", source.sender_handle,
                        runtime.coordinator_handle, frozenset({pin.id}))
    runtime.delivery = DeliveryContext(source, expected, report_root, intent_id,
                                       "attempt-retained-restart")
    runtime.message_rows = (RetainedWorkerFailure(
        runtime.run_id, source.task_id, "ctx_retained", "msg_123456789abe",
        source.sender_handle, "reports/failure.json", "2026-12-16T08:00:00Z"),)
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 53, target.task_id),)

    def bind_durable_launch(target_intent_id, attempt_id, outcome):
        current = restarted_store.get_intent(target_intent_id)
        return restarted_store.bind_dispatch(
            target_intent_id, expected_version=current.version, attempt_id=attempt_id,
            actual_dispatch_id=outcome.dispatch_id,
            authenticated_receipt_ref=f"receipt-{outcome.dispatch_id}")

    runtime.bind_launch = bind_durable_launch

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(52, 53))
    assert result.reports_ingested == 1
    assert result.report_conflicts == 0
    assert result.remediations_created == 1
    report_events = [event for event in restarted_store.events(intent_id)
                     if event["event_type"] == "ORCA_BLOCKER_REPORT"]
    assert len(report_events) == 1
    assert report_events[0]["event_id"] == "orca-msg:run_abcdef:msg_123456789abe"
    assert report_events[0]["payload"]["missing_dependencies"] == [pin.id]
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [target.task_id]


def test_raw_mail_cannot_nominate_a_retained_failure():
    source = registration(54, "task_retained_raw")
    runtime = FakeRuntime([source])
    runtime.message_rows = ({
        "run_id": runtime.run_id, "task_id": source.task_id,
        "dispatch_id": "ctx_abcdef", "message_id": "msg_123456789abc",
        "reported_by": source.sender_handle, "report_path": "reports/anything.json",
        "completed_at": "2026-12-16T08:00:00Z",
    },)
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=frozenset())
    assert result.reports_ingested == 0
    assert runtime.store.intents == {}


def test_live_report_readback_runtime_error_holds_source_and_runs_unrelated_ready_task(tmp_path):
    from tools.verification.orca_blocker_report import Expected

    pin = DependencyPin("live-readback-error", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    source = registration(55, "task_live_readback", DependencyContract((pin,), SCOPE), retry_limit=1)
    unrelated = registration(56, "task_live_unrelated")
    store = DependencyAdmissionStore(tmp_path / "live-readback-error.sqlite3")
    intent_id = seed_bound_attempt(
        store, source, dispatch_id="ctx_liveerr1", attempt_id="attempt-liveerr")
    runtime = FakeRuntime([source, unrelated])
    runtime.store = store
    runtime.failure_readback_error = RuntimeError("private adapter detail")
    report_root = tmp_path / "live-readback-report"
    (report_root / "reports").mkdir(parents=True)
    document = {
        "schema": "mjobs.orca_blocker_report", "version": 1,
        "run_id": SCOPE.run_id, "task_id": source.task_id, "dispatch_id": "ctx_liveerr1",
        "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
        "evidence_refs": [], "recommended_action": "wait", "summary": "proof pending",
    }
    (report_root / "reports" / "blocker.json").write_text(json.dumps(document), encoding="utf-8")
    runtime.delivery = DeliveryContext(
        source,
        Expected(SCOPE.run_id, source.task_id, "ctx_liveerr1", source.sender_handle,
                 runtime.coordinator_handle, frozenset({pin.id})),
        report_root, intent_id, "attempt-liveerr")
    runtime.message_rows = ({
        "id": "msg_123456789ab1", "run_id": SCOPE.run_id, "sequence": 1,
        "type": "worker_done", "from_handle": source.sender_handle,
        "to_handle": runtime.coordinator_handle,
        "payload": json.dumps({"taskId": source.task_id, "dispatchId": "ctx_liveerr1",
                               "outcome": "failed", "reportPath": "reports/blocker.json"}),
    },)
    use_durable_binder(runtime, store)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(source.issue_number, unrelated.issue_number))
    by_task = {candidate.task_id: candidate for candidate in result.candidates}
    assert by_task[source.task_id].state == "HELD_RETRY_READBACK"
    assert by_task[unrelated.task_id].state == "DISPATCHED"
    assert "private adapter detail" not in repr(result)
    source_intent = store.get_intent(intent_id)
    assert source_intent.state == "CLAIMED"
    assert not any(event["event_type"] == "WORKER_RESULT"
                   for event in store.events(intent_id, attempt_id="attempt-liveerr"))
    assert not any(event["event_type"] == "ORCA_BLOCKER_REPORT"
                   for event in store.events(intent_id, attempt_id="attempt-liveerr"))
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [unrelated.task_id]


@pytest.mark.parametrize("readback_error", [RuntimeError("adapter unavailable"), KeyError("receipt")])
def test_failed_task_readback_operational_error_holds_source_and_runs_unrelated_ready_task(
        tmp_path, readback_error):
    pin = DependencyPin("failed-readback-error", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    failed = registration(57, "task_failed_readback", DependencyContract((pin,), SCOPE), retry_limit=1)
    unrelated = registration(58, "task_failed_unrelated")
    store = DependencyAdmissionStore(tmp_path / "failed-readback-error.sqlite3")
    intent_id = seed_bound_attempt(
        store, failed, dispatch_id="ctx_failerr1", attempt_id="attempt-failerr")
    runtime = FakeRuntime([failed, unrelated], task_status={failed.task_id: "failed"})
    runtime.store = store
    runtime.failure_readback_error = readback_error
    use_durable_binder(runtime, store)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(failed.issue_number, unrelated.issue_number))
    by_task = {candidate.task_id: candidate for candidate in result.candidates}
    assert by_task[failed.task_id].state == "HELD_RETRY_READBACK"
    assert by_task[unrelated.task_id].state == "DISPATCHED"
    assert str(readback_error) not in repr(result)
    current = store.get_intent(intent_id)
    assert current.state == "CLAIMED"
    assert not any(event["event_type"] == "WORKER_RESULT"
                   for event in store.events(intent_id, attempt_id="attempt-failerr"))
    assert not any(event["event_type"] == "SETTLED_FAILURE_RETRY_AUTHORIZED"
                   for event in store.events(intent_id))
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [unrelated.task_id]


def test_retained_failure_readback_runtime_error_holds_source_and_runs_unrelated_ready_task(tmp_path):
    from tools.verification.dependency_admission_orca import RetainedWorkerFailure
    from tools.verification.orca_blocker_report import Expected

    pin = DependencyPin("retained-readback-error", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    failed = registration(59, "task_retained_readback", DependencyContract((pin,), SCOPE))
    unrelated = registration(60, "task_retained_unrelated")
    store = DependencyAdmissionStore(tmp_path / "retained-readback-error.sqlite3")
    intent_id = seed_bound_attempt(
        store, failed, dispatch_id="ctx_reterr1", attempt_id="attempt-reterr")
    store.record_worker_result(intent_id, attempt_id="attempt-reterr", dispatch_id="ctx_reterr1",
                               result="FAILED", outcome="settled worker failure")
    runtime = FakeRuntime([failed, unrelated], task_status={failed.task_id: "failed"})
    runtime.store = DependencyAdmissionStore(tmp_path / "retained-readback-error.sqlite3")
    runtime.failure_readback_error = RuntimeError("private adapter detail")
    report_root = tmp_path / "retained-readback-report"
    (report_root / "reports").mkdir(parents=True)
    (report_root / "reports" / "blocker.json").write_text("{}", encoding="utf-8")
    expected = Expected(SCOPE.run_id, failed.task_id, "ctx_reterr1", failed.sender_handle,
                        runtime.coordinator_handle, frozenset({pin.id}))
    runtime.delivery = DeliveryContext(failed, expected, report_root, intent_id, "attempt-reterr")
    runtime.message_rows = (RetainedWorkerFailure(
        SCOPE.run_id, failed.task_id, "ctx_reterr1", "msg_123456789ab2",
        failed.sender_handle, "reports/blocker.json", "2026-12-16T08:00:00Z"),)
    use_durable_binder(runtime, runtime.store)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(failed.issue_number, unrelated.issue_number))
    by_task = {candidate.task_id: candidate for candidate in result.candidates}
    assert by_task[failed.task_id].state == "HELD_RETRY_READBACK"
    assert by_task[unrelated.task_id].state == "DISPATCHED"
    assert "private adapter detail" not in repr(result)
    assert [event["event_type"] for event in runtime.store.events(intent_id)
            if event["event_type"] == "ORCA_BLOCKER_REPORT"] == []
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [unrelated.task_id]


def test_two_controllers_share_one_durable_claim_and_only_one_starts(tmp_path):
    store = DependencyAdmissionStore(tmp_path / "shared-admission.sqlite3")
    reg = registration()
    barrier = Barrier(2)

    class SharedRuntime(FakeRuntime):
        def __init__(self):
            super().__init__([reg])
            self.store = store

        def gates(self, run_id, task_id):
            barrier.wait(timeout=5)
            return self._gate

        def bind_launch(self, intent_id, attempt_id, outcome):
            intent = store.get_intent(intent_id)
            return store.bind_dispatch(
                intent_id,
                expected_version=intent.version,
                attempt_id=attempt_id,
                actual_dispatch_id=outcome.dispatch_id,
                authenticated_receipt_ref=f"orca-receipt-{outcome.dispatch_id}",
            )

    runtimes = [SharedRuntime(), SharedRuntime()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda runtime: reconcile_once(
            runtime=runtime,
            run_id=runtime.run_id,
            eligible_issue_numbers=frozenset({reg.issue_number}),
        ), runtimes))
    launches = [call for runtime in runtimes for call in runtime.calls if call[0] == "launch"]
    assert len(launches) == 1
    intent_id = next(row.intent_id for result in results for row in result.candidates if row.intent_id)
    claims = [event for event in store.events(intent_id) if event["event_type"] == "CLAIMED"]
    assert len(claims) == 1
    assert all(result.candidates[0].state in {"DISPATCHED", "CLAIMED", "PENDING"}
               for result in results), [result.candidates[0] for result in results]


def test_graph_missing_prerequisite_schedules_approved_target_before_any_start():
    pin = DependencyPin("dep-graph", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(41, "task_abcdef", DependencyContract((pin,), SCOPE))
    target = registration(42, "task_ghijkl")
    runtime = FakeRuntime([source, target])
    runtime.evidence_by_task[source.task_id] = EvaluationContext(
        facts={pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                                    producer_actor_id="producer", scope=SCOPE)},
        scope=SCOPE,
        trusted_verifier_ids=runtime.trusted_verifier_ids,
    )
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 42, target.task_id),)
    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 42))
    launches = [call for call in runtime.calls if call[0] == "launch"]
    assert len(launches) == 1 and launches[0][1] == target.task_id
    assert result.candidates[0].task_id == source.task_id
    assert result.candidates[0].state == "temporarily_pending"
    create_index = next(index for index, call in enumerate(runtime.store.calls) if call[0] == "remediation")
    launch_index = next(index for index, call in enumerate(runtime.store.calls) if call[0] == "claim")
    assert create_index < launch_index


def test_shared_remediation_unblocks_more_current_consumers_before_single_consumer_tie():
    shared_pin = DependencyPin("dep-shared-priority", DependencyKind.PRODUCER_TASK,
                               "task_shared_producer", producer_actor_id="shared-actor")
    single_pin = DependencyPin("dep-single-priority", DependencyKind.PRODUCER_TASK,
                               "task_single_producer", producer_actor_id="single-actor")
    tie_pin = DependencyPin("dep-tie-priority", DependencyKind.PRODUCER_TASK,
                            "task_tie_producer", producer_actor_id="tie-actor")

    single_target = registration(43, "task_single_remediation")
    shared_target = registration(42, "task_shared_remediation")
    tied_target = registration(44, "task_tied_remediation")
    unrelated = registration(45, "task_unrelated_priority")
    single_consumer = registration(50, "task_single_consumer",
                                   DependencyContract((single_pin,), SCOPE))
    shared_consumers = (
        registration(51, "task_shared_consumer_a", DependencyContract((shared_pin,), SCOPE)),
        registration(52, "task_shared_consumer_b", DependencyContract((shared_pin,), SCOPE)),
    )
    tied_consumer = registration(53, "task_tied_consumer",
                                 DependencyContract((tie_pin,), SCOPE))
    runtime = FakeRuntime([
        single_target, shared_target, tied_target, unrelated, single_consumer,
        *shared_consumers, tied_consumer,
    ])
    for consumer in (single_consumer, *shared_consumers, tied_consumer):
        runtime.evidence_by_task[consumer.task_id] = pending_context(consumer.contract)
    runtime.rules = (
        RemediationRule("temporary_missing_evidence", single_pin.id,
                        single_target.issue_number, single_target.task_id),
        RemediationRule("temporary_missing_evidence", shared_pin.id,
                        shared_target.issue_number, shared_target.task_id),
        RemediationRule("temporary_missing_evidence", tie_pin.id,
                        tied_target.issue_number, tied_target.task_id),
    )
    # Selector order prefers the one-consumer target over the two-consumer target.
    eligible = (43, 42, 44, 45, 50, 51, 52, 53)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=eligible)

    launched = [call[1] for call in runtime.calls if call[0] == "launch"]
    assert launched == [shared_target.task_id, single_target.task_id,
                        tied_target.task_id, unrelated.task_id]
    assert result.remediations_created == 3
    assert all(any(row.issue_number == task.issue_number and row.state == "DISPATCHED"
                   for row in result.candidates)
               for task in (shared_target, single_target, tied_target, unrelated))


def test_approved_plan_materializes_shared_exact_pin_once_and_unrelated_ready_continues():
    pin = DependencyPin("dep-plan", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    contract = DependencyContract((pin,), SCOPE)
    source_a = registration(41, "task_source_a", contract)
    source_b = registration(44, "task_source_b", contract)
    unrelated = registration(43, "task_unrelated")
    target = materialized_registration(42, "task_producer")
    runtime = FakeRuntime([source_a, source_b, unrelated])
    pending = EvaluationContext(
        facts={pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                                    producer_actor_id="producer", scope=SCOPE)},
        scope=SCOPE, trusted_verifier_ids=runtime.trusted_verifier_ids,
    )
    runtime.evidence_by_task[source_a.task_id] = pending
    runtime.evidence_by_task[source_b.task_id] = pending
    runtime.materialization_result = target
    runtime.task_readback = SimpleNamespace(
        run_id=runtime.run_id, task_id=target.task_id, task_status="ready",
        verdict="absent", quiescent=True, needs_intervention=False,
        dispatches=(), retry_candidate=None)
    runtime.rules = (RemediationRule(
        "temporary_missing_evidence", pin.id, 42, approved_plan_id="approved-plan-1"),)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 44, 42, 43))

    calls = [call for call in runtime.calls if call[0] == "materialize_remediation"]
    assert len(calls) == 1
    assert calls[0][2:] == (source_a.task_id, pin.id)
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [target.task_id, unrelated.task_id]
    assert any(row.issue_number == 42 and row.state == "DISPATCHED" for row in result.candidates)
    assert result.remediations_created == 1
    assert len([call for call in runtime.calls if call[0] == "reconcile_task"]) == 1
    admitted = next(intent for intent in runtime.store.intents.values()
                    if intent.task_id == target.task_id)
    assert admitted.state == "CLAIMED" and admitted.dispatch_id == runtime._outcome.dispatch_id


@pytest.mark.parametrize("readback", [
    None,
    # Exact run/task fields are required; absent fields cannot inherit the request.
    SimpleNamespace(task_id="task_producer", task_status="ready", verdict="absent",
                    quiescent=True, needs_intervention=False, dispatches=(), retry_candidate=None),
    SimpleNamespace(run_id="run_abcdef", task_status="ready", verdict="absent",
                    quiescent=True, needs_intervention=False, dispatches=(), retry_candidate=None),
    SimpleNamespace(run_id="run_other", task_id="task_producer", task_status="ready",
                    verdict="absent", quiescent=True, needs_intervention=False,
                    dispatches=(), retry_candidate=None),
    SimpleNamespace(run_id="run_abcdef", task_id="task_other", task_status="ready",
                    verdict="absent", quiescent=True, needs_intervention=False,
                    dispatches=(), retry_candidate=None),
    SimpleNamespace(run_id="run_abcdef", task_id="task_producer", task_status="dispatched",
                    verdict="absent", quiescent=True, needs_intervention=False,
                    dispatches=(), retry_candidate=None),
    SimpleNamespace(run_id="run_abcdef", task_id="task_producer", task_status="ready",
                    verdict="single", quiescent=False, needs_intervention=True,
                    dispatches=(), retry_candidate=None),
    # Contradictory dispatch identity cannot be hidden by ready/absent flags.
    SimpleNamespace(run_id="run_abcdef", task_id="task_producer", task_status="ready",
                    verdict="absent", quiescent=True, needs_intervention=False,
                    dispatches=(), retry_candidate=None, dispatch_id="ctx_unexpected"),
    SimpleNamespace(run_id="run_abcdef", task_id="task_producer", task_status="ready",
                    verdict="absent", quiescent=True, needs_intervention=False,
                    dispatches=()),
])
def test_materialized_target_without_exact_safe_fresh_readback_creates_no_worker_intent(readback):
    pin = DependencyPin("dep-plan-readback", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(41, "task_source", DependencyContract((pin,), SCOPE))
    unrelated = registration(43, "task_unrelated")
    target = materialized_registration(42, "task_producer")
    runtime = FakeRuntime([source, unrelated])
    runtime.evidence_by_task[source.task_id] = EvaluationContext(
        facts={pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                                    producer_actor_id="producer", scope=SCOPE)},
        scope=SCOPE, trusted_verifier_ids=runtime.trusted_verifier_ids,
    )
    runtime.materialization_result = target
    runtime.task_readback = readback
    runtime.rules = (RemediationRule(
        "temporary_missing_evidence", pin.id, 42, approved_plan_id="approved-plan-1"),)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 42, 43))

    assert not any(call[0] == "remediation" for call in runtime.store.calls)
    assert not any(intent.task_id == target.task_id for intent in runtime.store.intents.values())
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [unrelated.task_id]
    assert any(row.issue_number == 42 and row.state == "HELD_REMEDIATION_PLAN"
               for row in result.candidates)


@pytest.mark.parametrize("mismatch", ["issue", "scope", "campaign", "placement", "producer", "actor"])
def test_materialized_registration_must_match_approved_issue_scope_and_plan(mismatch):
    pin = DependencyPin("dep-plan-config", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(41, "task_source", DependencyContract((pin,), SCOPE))
    unrelated = registration(43, "task_unrelated")
    target = materialized_registration(42, "task_producer")
    if mismatch == "issue":
        target = replace(target, issue_number=99)
    elif mismatch == "scope":
        target = replace(target, contract=DependencyContract(
            (pin,), ScopeIdentity("project-other", SCOPE.run_id, SCOPE.campaign_id)))
    elif mismatch == "campaign":
        target = replace(target, campaign_fingerprint="c" * 64)
    elif mismatch == "placement":
        target = replace(target, placement=object())
    elif mismatch == "producer":
        target = replace(target, task_id="task_other")
    elif mismatch == "actor":
        target = replace(target, actor_id="untrusted-task-result")
    runtime = FakeRuntime([source, unrelated])
    runtime.evidence_by_task[source.task_id] = EvaluationContext(
        facts={pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                                    producer_actor_id="producer", scope=SCOPE)},
        scope=SCOPE, trusted_verifier_ids=runtime.trusted_verifier_ids,
    )
    runtime.materialization_result = target
    runtime.task_readback = SimpleNamespace(
        run_id=runtime.run_id, task_id=target.task_id, task_status="ready",
        verdict="absent", quiescent=True, needs_intervention=False,
        dispatches=(), retry_candidate=None)
    runtime.rules = (RemediationRule(
        "temporary_missing_evidence", pin.id, 42, approved_plan_id="approved-plan-1"),)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 42, 43))

    assert not any(call[0] == "remediation" for call in runtime.store.calls)
    assert not any(intent.task_id in {"task_producer", "task_other"}
                   for intent in runtime.store.intents.values())
    assert [call[1] for call in runtime.calls if call[0] == "launch"] == [unrelated.task_id]
    assert any(row.issue_number == 42 and row.state == "HELD_REMEDIATION_PLAN"
               for row in result.candidates)


def test_null_sender_is_rejected_for_an_active_registration():
    reg = replace(registration(), sender_handle=None)
    runtime = FakeRuntime([reg])

    with pytest.raises(ValueError, match="campaign registrations are malformed"):
        reconcile_once(runtime=runtime, run_id=runtime.run_id,
                       eligible_issue_numbers=(reg.issue_number,))

    assert not any(call[0] == "launch" for call in runtime.calls)
    assert runtime.store.intents == {}


def test_null_sender_materialized_task_cannot_supply_a_report_context():
    from tools.verification.orca_blocker_report import Expected

    pin = DependencyPin("dep-null-report", DependencyKind.PRODUCER_TASK,
                        "task_producer", producer_actor_id="producer")
    source = registration(41, "task_source", DependencyContract((pin,), SCOPE))
    target = materialized_registration(42, "task_producer")
    runtime = FakeRuntime([source])
    runtime.evidence_by_task[source.task_id] = pending_context(source.contract)
    runtime.message_rows = ({"id": "msg_unregistered", "run_id": runtime.run_id},)
    runtime.delivery = DeliveryContext(
        target,
        Expected(runtime.run_id, target.task_id, "ctx_fake", "worker-agent",
                 f"run:{runtime.run_id}", frozenset({pin.id})),
        Path("missing-report-root"), "intent-unregistered", "attempt-unregistered",
    )

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 42))

    assert result.reports_ingested == 0
    assert runtime.store.intents == {}
    assert any(call[0] == "delivery_context" for call in runtime.calls)


def test_approved_plan_is_held_by_source_gates_and_never_calls_runtime_materializer():
    pin = DependencyPin("dep-plan-held", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(41, "task_source", DependencyContract((pin,), SCOPE))
    runtime = FakeRuntime([source], gate=Gates(True, False, False, False, True, "owner-hold"))
    runtime.evidence_by_task[source.task_id] = EvaluationContext(
        facts={pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                                    producer_actor_id="producer", scope=SCOPE)},
        scope=SCOPE, trusted_verifier_ids=runtime.trusted_verifier_ids,
    )
    runtime.rules = (RemediationRule(
        "temporary_missing_evidence", pin.id, 42, approved_plan_id="approved-plan-1"),)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 42))

    assert not any(call[0] == "materialize_remediation" for call in runtime.calls)
    assert not any(call[0] == "launch" for call in runtime.calls)
    assert any(row.issue_number == 42 and row.state == "HELD_REMEDIATION_PLAN"
               for row in result.candidates)


def test_approved_plan_materializer_hold_is_bounded_and_does_not_create_intent():
    pin = DependencyPin("dep-plan-readback", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(41, "task_source", DependencyContract((pin,), SCOPE))
    runtime = FakeRuntime([source])
    runtime.evidence_by_task[source.task_id] = EvaluationContext(
        facts={pin.id: ProducerFact(pin.id, pin.kind, pin.producer_task_id, FactState.PENDING,
                                    producer_actor_id="producer", scope=SCOPE)},
        scope=SCOPE, trusted_verifier_ids=runtime.trusted_verifier_ids,
    )
    runtime.materialization_result = RemediationMaterializationHold("store_uncertain")
    runtime.rules = (RemediationRule(
        "temporary_missing_evidence", pin.id, 42, approved_plan_id="approved-plan-1"),)

    result = reconcile_once(runtime=runtime, run_id=runtime.run_id,
                            eligible_issue_numbers=(41, 42))

    assert len([call for call in runtime.calls if call[0] == "materialize_remediation"]) == 1
    assert not any(call[0] == "remediation" for call in runtime.store.calls)
    assert not any(call[0] == "launch" for call in runtime.calls)
    assert any(row.issue_number == 42 and row.state == "HELD_REMEDIATION_PLAN"
               for row in result.candidates)


def test_authenticated_worker_done_wake_runs_one_pass_only_after_exact_verification():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.worker_done_wake = VerifiedWorkerDoneWake(
        runtime.run_id, reg.task_id, "ctx_abcdef", "msg_abcdef", "succeeded", "verified-receipt")
    order = []

    result = run_worker_done_wake_pass(
        selector_loader=lambda: (order.append("selector") or {"state": "READY", "candidates": [{"issue": 41}]}),
        runtime=runtime, run_id=runtime.run_id, task_id=reg.task_id,
        dispatch_id="ctx_abcdef", message_id="msg_abcdef",
    )

    assert order == ["selector"]
    assert runtime.calls[0] == ("verify_worker_done_wake", runtime.run_id, reg.task_id,
                                "ctx_abcdef", "msg_abcdef")
    assert result.candidates[0].state == "DISPATCHED"


def test_worker_done_wake_requires_authenticated_receipt_before_selector():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.worker_done_wake = VerifiedWorkerDoneWake(
        runtime.run_id, reg.task_id, "ctx_wrong", "msg_abcdef", "succeeded", "verified-receipt")
    selector_calls = []

    with pytest.raises(ValueError):
        run_worker_done_wake_pass(
            selector_loader=lambda: selector_calls.append(True), runtime=runtime,
            run_id=runtime.run_id, task_id=reg.task_id,
            dispatch_id="ctx_abcdef", message_id="msg_abcdef",
        )

    assert selector_calls == []
    assert not any(call[0] == "launch" for call in runtime.calls)


def test_replayed_worker_done_wake_uses_same_durable_launch_claim():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.worker_done_wake = VerifiedWorkerDoneWake(
        runtime.run_id, reg.task_id, "ctx_abcdef", "msg_abcdef", "succeeded", "verified-receipt")
    selector_calls = []
    for _ in range(2):
        run_worker_done_wake_pass(
            selector_loader=lambda: (selector_calls.append(True) or {
                "state": "READY", "candidates": [{"issue": reg.issue_number}]}),
            runtime=runtime, run_id=runtime.run_id, task_id=reg.task_id,
            dispatch_id="ctx_abcdef", message_id="msg_abcdef",
        )

    assert len(selector_calls) == 2
    assert len([call for call in runtime.calls if call[0] == "launch"]) == 1
    assert len([call for call in runtime.store.calls if call[0] == "claim"]) == 1


def test_authenticated_but_unregistered_worker_done_does_not_load_selector():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.worker_done_wake = VerifiedWorkerDoneWake(
        runtime.run_id, "task_foreign", "ctx_abcdef", "msg_abcdef", "succeeded", "verified-receipt")
    selector_calls = []

    with pytest.raises(ValueError):
        run_worker_done_wake_pass(
            selector_loader=lambda: selector_calls.append(True), runtime=runtime,
            run_id=runtime.run_id, task_id="task_foreign",
            dispatch_id="ctx_abcdef", message_id="msg_abcdef",
        )

    assert selector_calls == []
    assert not any(call[0] == "launch" for call in runtime.calls)


def test_approved_verifier_success_wake_is_accepted_but_not_used_as_evidence():
    reg = registration()
    runtime = FakeRuntime([reg])
    runtime.worker_done_wake = VerifiedWorkerDoneWake(
        runtime.run_id, "trusted-verifier", "ctx_verify01", "msg_verify01",
        "succeeded", "verified-receipt")
    selector_calls = []

    result = run_worker_done_wake_pass(
        selector_loader=lambda: (selector_calls.append(True) or {
            "state": "READY", "candidates": [{"issue": reg.issue_number}]}),
        runtime=runtime, run_id=runtime.run_id, task_id="trusted-verifier",
        dispatch_id="ctx_verify01", message_id="msg_verify01",
    )

    assert selector_calls == [True]
    assert result.candidates[0].state == "DISPATCHED"
    assert len([call for call in runtime.calls if call[0] == "evidence"]) == 1


def test_report_obligation_survives_store_restart_and_aged_out_inbox(tmp_path):
    from tools.verification.dependency_admission_controller import _identity
    from tools.verification.orca_blocker_report import Expected

    pin = DependencyPin("dep-replay", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(41, "task_abcdef", DependencyContract((pin,), SCOPE))
    target = registration(42, "task_ghijkl")
    path = tmp_path / "durable-replay.sqlite3"
    store = DependencyAdmissionStore(path)
    source_intent_id = _identity("intent", SCOPE.run_id, source.task_id,
                                 SCOPE.campaign_id, source.contract.fingerprint)
    store.admit_intent(
        intent_id=source_intent_id, task_id=source.task_id, run_id=SCOPE.run_id,
        campaign_id=SCOPE.campaign_id, contract_fingerprint=source.contract.fingerprint,
        campaign_fingerprint=PFP, retry_limit=2, expected_version=0,
    )
    claimed = store.claim_delivery(source_intent_id, expected_version=1,
                                   attempt_id="attempt-report-1")
    store.bind_dispatch(source_intent_id, expected_version=claimed.version,
                        attempt_id=claimed.attempt_id, actual_dispatch_id="ctx_abcdef",
                        authenticated_receipt_ref="orca-receipt-ctx_abcdef")
    runtime = FakeRuntime([source, target])
    runtime.store = store
    runtime.settled_failure = SettledFailureReceipt(
        SCOPE.run_id, source.task_id, "ctx_abcdef", "FAILED", "authenticated-report-failure")
    runtime.evidence_by_task[source.task_id] = pending_context(source.contract)
    report_root = tmp_path / "report-workspace"
    (report_root / "reports").mkdir(parents=True)
    report_data = {
        "schema": "mjobs.orca_blocker_report", "version": 1,
        "run_id": SCOPE.run_id, "task_id": source.task_id, "dispatch_id": "ctx_abcdef",
        "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
        "evidence_refs": [{"type": "sha256", "value": "a" * 64}],
        "recommended_action": "wait", "summary": "awaiting prerequisite",
    }
    (report_root / "reports" / "blocker.json").write_text(json.dumps(report_data), encoding="utf-8")
    message = {
        "id": "msg_87654321abcd", "run_id": SCOPE.run_id, "sequence": 4,
        "type": "worker_done", "from_handle": source.sender_handle,
        "to_handle": runtime.coordinator_handle,
        "payload": json.dumps({"taskId": source.task_id, "dispatchId": "ctx_abcdef",
                               "outcome": "failed", "reportPath": "reports/blocker.json"}),
    }
    runtime.delivery = DeliveryContext(
        source,
        Expected(SCOPE.run_id, source.task_id, "ctx_abcdef", source.sender_handle,
                 runtime.coordinator_handle, frozenset({pin.id})),
        report_root, source_intent_id, "attempt-report-1",
    )
    runtime.message_rows = (message,)
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 42, target.task_id),)
    real_create = store.create_remediation
    failed_once = {"remaining": 2}

    def fail_first_insert(**kwargs):
        if failed_once["remaining"]:
            failed_once["remaining"] -= 1
            raise OSError("temporary local store failure")
        return real_create(**kwargs)

    store.create_remediation = fail_first_insert
    first = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                           eligible_issue_numbers=(41, 42))
    assert first.reports_ingested == 1
    assert first.remediations_created == 0
    assert not any(call[0] == "launch" for call in runtime.calls)
    assert len(store.events(source_intent_id)) >= 2

    restarted_store = DependencyAdmissionStore(path)
    restarted = FakeRuntime([source, target])
    restarted.store = restarted_store
    restarted.evidence_by_task[source.task_id] = runtime.evidence_by_task[source.task_id]
    restarted.rules = runtime.rules
    restarted.message_rows = ()  # delivery has aged out; the journal is authoritative
    second = reconcile_once(runtime=restarted, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(41, 42))
    remediation_id = _identity("remediation", SCOPE.campaign_id,
                               pin.id, target.task_id, target.contract.fingerprint)
    assert restarted_store.get_intent(remediation_id).task_id == target.task_id
    assert second.remediations_created == 1
    launches = [call for call in restarted.calls if call[0] == "launch"]
    assert len(launches) == 1 and launches[0][1] == target.task_id


@pytest.mark.parametrize("reverse", [False, True])
def test_each_ready_candidate_uses_its_own_contract_fingerprint(reverse):
    from tools.verification.dependency_admission_controller import _identity

    pin_a = DependencyPin("proof-a", DependencyKind.PRODUCER_TASK, "producer-a",
                          producer_actor_id="actor-a")
    pin_b = DependencyPin("proof-b", DependencyKind.PRODUCER_TASK, "producer-b",
                          producer_actor_id="actor-b")
    first = registration(51, "task_first", DependencyContract((pin_a,), SCOPE))
    second = registration(52, "task_second", DependencyContract((pin_b,), SCOPE))
    rows = [first, second]
    if reverse:
        rows.reverse()
    runtime = FakeRuntime(rows)
    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=tuple(reg.issue_number for reg in rows))
    by_task = {row.task_id: row for row in result.candidates}
    for reg in (first, second):
        expected = _identity("intent", SCOPE.run_id, reg.task_id,
                             SCOPE.campaign_id, reg.contract.fingerprint)
        assert by_task[reg.task_id].intent_id == expected
        assert runtime.store.get_intent(expected).contract_fingerprint == reg.contract.fingerprint


@pytest.mark.parametrize("preexisting", [False, True])
def test_replayed_resolved_report_does_not_recreate_or_claim_pending_remediation(preexisting):
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("dep-resolved", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(61, "task_source", DependencyContract((pin,), SCOPE))
    target = registration(62, "task_target")
    runtime = FakeRuntime([source, target])
    source_id = _identity("intent", SCOPE.run_id, source.task_id,
                          SCOPE.campaign_id, source.contract.fingerprint)
    source_intent = Intent(source_id, source.task_id, SCOPE.run_id, SCOPE.campaign_id,
                           source.contract.fingerprint, PFP, state="CLAIMED",
                           attempt_id="attempt-current", dispatch_id="ctx_current")
    source_intent.events = {"event-report": ("ORCA_BLOCKER_REPORT", {
        "schema_version": 1, "run_id": SCOPE.run_id, "task_id": source.task_id,
        "dispatch_id": "ctx_current", "sequence": 1, "message_id": "msg_123456789abc",
        "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
        "transport": "report_path", "evidence_verified": False,
        "authorizes_remediation": False,
    })}
    runtime.store.intents[source_id] = source_intent
    rem_id = _identity("remediation", SCOPE.campaign_id, pin.id,
                       target.task_id, target.contract.fingerprint)
    if preexisting:
        runtime.store.create_remediation(intent_id=rem_id, task_id=target.task_id,
            run_id=SCOPE.run_id, campaign_id=SCOPE.campaign_id, prerequisite_key=pin.id,
            contract_fingerprint=target.contract.fingerprint,
            campaign_fingerprint=target.campaign_fingerprint, retry_limit=0)
    runtime.evidence_by_task[source.task_id] = verified_context(source.contract)
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 62, target.task_id),)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(61, 62))
    assert result.remediations_created == 0
    assert not any(call[0] == "claim" and call[1] == rem_id for call in runtime.store.calls)
    if preexisting:
        assert runtime.store.get_intent(rem_id).state == "PENDING"
        assert next(row for row in result.candidates if row.task_id == target.task_id).state == "HELD_OBSOLETE_REMEDIATION"
        assert not any(call[0] == "launch" and call[1] == target.task_id for call in runtime.calls)
    else:
        assert rem_id not in runtime.store.intents


def test_replay_keeps_other_still_blocked_consumer_actionable():
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("dep-shared", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    resolved = registration(71, "task_resolved", DependencyContract((pin,), SCOPE))
    still_blocked = registration(72, "task_blocked", DependencyContract((pin,), SCOPE))
    target = registration(73, "task_remediation")
    runtime = FakeRuntime([resolved, still_blocked, target])
    for index, source in enumerate((resolved, still_blocked)):
        intent_id = _identity("intent", SCOPE.run_id, source.task_id,
                              SCOPE.campaign_id, source.contract.fingerprint)
        intent = Intent(intent_id, source.task_id, SCOPE.run_id, SCOPE.campaign_id,
                        source.contract.fingerprint, PFP, state="CLAIMED",
                        attempt_id=f"attempt-{index}", dispatch_id=f"ctx_{index}")
        intent.events = {f"event-{index}": ("ORCA_BLOCKER_REPORT", {
            "schema_version": 1, "run_id": SCOPE.run_id, "task_id": source.task_id,
            "dispatch_id": f"ctx_{index}", "sequence": index,
            "message_id": f"msg_123456789ab{index}",
            "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
            "transport": "report_path", "evidence_verified": False,
            "authorizes_remediation": False,
        })}
        runtime.store.intents[intent_id] = intent
    runtime.evidence_by_task[resolved.task_id] = verified_context(resolved.contract)
    runtime.evidence_by_task[still_blocked.task_id] = pending_context(still_blocked.contract)
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 73, target.task_id),)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(71, 72, 73))
    assert result.remediations_created == 1
    rem_id = _identity("remediation", SCOPE.campaign_id, pin.id,
                       target.task_id, target.contract.fingerprint)
    assert runtime.store.get_intent(rem_id).task_id == target.task_id
    assert any(call[0] == "launch" and call[1] == target.task_id for call in runtime.calls)


def test_verified_blocker_replay_after_restart_leaves_pending_remediation_unlaunched(tmp_path):
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("dep-restart-resolved", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(74, "task_restart_source", DependencyContract((pin,), SCOPE))
    target = registration(75, "task_restart_target")
    path = tmp_path / "resolved-replay.sqlite3"
    store = DependencyAdmissionStore(path)
    source_id = _identity("intent", SCOPE.run_id, source.task_id,
                          SCOPE.campaign_id, source.contract.fingerprint)
    admitted = store.admit_intent(
        intent_id=source_id, task_id=source.task_id, run_id=SCOPE.run_id,
        campaign_id=SCOPE.campaign_id, contract_fingerprint=source.contract.fingerprint,
        campaign_fingerprint=PFP, retry_limit=0, expected_version=0,
    )
    claimed = store.claim_delivery(source_id, expected_version=admitted.version,
                                   attempt_id="attempt-replay")
    store.bind_dispatch(source_id, expected_version=claimed.version,
                        attempt_id=claimed.attempt_id, actual_dispatch_id="ctx_replay",
                        authenticated_receipt_ref="orca-receipt-ctx_replay")
    store.record_worker_result(source_id, attempt_id=claimed.attempt_id,
                               dispatch_id="ctx_replay", result="FAILED",
                               outcome="settled worker failure")
    store.record_event(source_id, attempt_id=claimed.attempt_id, event_id="blocker-replay",
        event_type="ORCA_BLOCKER_REPORT", payload={
            "schema_version": 1, "run_id": SCOPE.run_id, "task_id": source.task_id,
            "campaign_id": SCOPE.campaign_id,
            "contract_fingerprint": source.contract.fingerprint,
            "campaign_fingerprint": PFP,
            "dispatch_id": "ctx_replay", "sequence": 1, "message_id": "msg_123456789abc",
            "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
            "transport": "report_path", "evidence_verified": False,
            "authorizes_remediation": False,
        })
    rem_id = _identity("remediation", SCOPE.campaign_id, pin.id,
                       target.task_id, target.contract.fingerprint)
    store.create_remediation(
        intent_id=rem_id, task_id=target.task_id, run_id=SCOPE.run_id,
        campaign_id=SCOPE.campaign_id, prerequisite_key=pin.id,
        contract_fingerprint=target.contract.fingerprint,
        campaign_fingerprint=target.campaign_fingerprint, retry_limit=0,
    )
    restarted = DependencyAdmissionStore(path)
    runtime = FakeRuntime([source, target])
    runtime.store = restarted
    runtime.evidence_by_task[source.task_id] = verified_context(source.contract)
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 75, target.task_id),)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(74, 75))
    assert result.remediations_created == 0
    assert restarted.get_intent(rem_id).state == "PENDING"
    assert not any(call[0] == "launch" and call[1] == target.task_id for call in runtime.calls)
    assert next(row for row in result.candidates if row.task_id == target.task_id).state == "HELD_OBSOLETE_REMEDIATION"


def test_stale_attempt_report_is_not_replayed_as_current_obligation():
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("dep-stale", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(81, "task_stale", DependencyContract((pin,), SCOPE))
    target = registration(82, "task_target")
    runtime = FakeRuntime([source, target])
    intent_id = _identity("intent", SCOPE.run_id, source.task_id,
                          SCOPE.campaign_id, source.contract.fingerprint)
    intent = Intent(intent_id, source.task_id, SCOPE.run_id, SCOPE.campaign_id,
                    source.contract.fingerprint, PFP, state="CLAIMED",
                    attempt_id="attempt-new", dispatch_id="ctx_new")
    intent.events = {"old-report": ("ORCA_BLOCKER_REPORT", {
        "schema_version": 1, "run_id": SCOPE.run_id, "task_id": source.task_id,
        "dispatch_id": "ctx_old", "sequence": 1, "message_id": "msg_123456789abc",
        "class": "temporary_missing_evidence", "missing_dependencies": [pin.id],
        "transport": "report_path", "evidence_verified": False,
        "authorizes_remediation": False,
    })}
    # FakeStore exposes its active attempt on every row, so use a tiny override
    # to model durable journal lineage from the previous attempt.
    runtime.store.intents[intent_id] = intent
    runtime.store.events = lambda iid, attempt_id=None: [
        {"event_id": "old-report", "attempt_id": "attempt-old",
         "event_type": "ORCA_BLOCKER_REPORT", "payload": intent.events["old-report"][1],
         "created_at": 1}
    ]
    runtime.evidence_by_task[source.task_id] = verified_context(source.contract)
    runtime.rules = (RemediationRule("temporary_missing_evidence", pin.id, 82, target.task_id),)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(81, 82))
    assert result.remediations_created == 0
    assert not any(call[0] == "remediation" for call in runtime.store.calls)


def test_unversioned_report_holds_only_its_source_and_unrelated_ready_work_proceeds():
    from tools.verification.dependency_admission_controller import _identity

    pin = DependencyPin("dep-unknown", DependencyKind.PRODUCER_TASK, "task_producer",
                        producer_actor_id="producer")
    source = registration(91, "task_unknown", DependencyContract((pin,), SCOPE))
    unrelated = registration(92, "task_unrelated")
    runtime = FakeRuntime([source, unrelated])
    intent_id = _identity("intent", SCOPE.run_id, source.task_id,
                          SCOPE.campaign_id, source.contract.fingerprint)
    intent = Intent(intent_id, source.task_id, SCOPE.run_id, SCOPE.campaign_id,
                    source.contract.fingerprint, PFP, state="CLAIMED",
                    attempt_id="attempt-current", dispatch_id="ctx_current")
    intent.events = {"unknown-format": ("ORCA_BLOCKER_REPORT", {"run_id": SCOPE.run_id})}
    runtime.store.intents[intent_id] = intent
    runtime.evidence_by_task[source.task_id] = pending_context(source.contract)

    result = reconcile_once(runtime=runtime, run_id=SCOPE.run_id,
                            eligible_issue_numbers=(91, 92))
    by_task = {row.task_id: row for row in result.candidates}
    assert by_task[source.task_id].state == "HELD_REPORT_CONFLICT"
    assert by_task[unrelated.task_id].state == "DISPATCHED"


def test_selector_eligibility_is_strict_and_limits_selection_to_reported_candidates():
    assert selector_eligible_issue_numbers({"state": "READY", "candidates": [{"issue": 7}]}) == frozenset({7})
    assert selector_eligible_issue_numbers({"state": "EMPTY", "candidates": []}) == frozenset()
    with pytest.raises(ValueError):
        selector_eligible_issue_numbers({"state": "BLOCKED_SOURCE", "candidates": []})
    with pytest.raises(ValueError):
        selector_eligible_issue_numbers({"state": "READY", "candidates": [{"issue": True}]})


def test_explicit_campaign_cli_uses_live_selector_and_injected_fake_runtime(monkeypatch, capsys):
    import tools.verification.dependency_admission_controller as controller_module

    reg = registration()
    runtime = FakeRuntime([reg])
    monkeypatch.setattr(queue_module, "live_snapshot", lambda: {"live": True})
    monkeypatch.setattr(queue_module, "evaluate", lambda snapshot, limit: {
        "state": "READY", "candidates": [{"issue": reg.issue_number, "priority": "P1"}],
    })
    monkeypatch.setattr(controller_module, "load_runtime", lambda: runtime)
    assert queue_module.main(["--admission-reconcile"]) == 0
    assert any(call[0] == "launch" for call in runtime.calls)
    assert '"state": "READY"' in capsys.readouterr().out


def test_explicit_campaign_cli_refuses_synthetic_or_dry_run_inputs(monkeypatch, capsys):
    import tools.verification.dependency_admission_controller as controller_module

    def unexpected_runtime():
        raise AssertionError("runtime must not load for a dry-run combination")

    monkeypatch.setattr(controller_module, "load_runtime", unexpected_runtime)
    assert queue_module.main(["--admission-reconcile", "--dry-run"]) == 2
    output = capsys.readouterr().out
    assert '"state": "BLOCKED_SOURCE"' in output
    assert "--admission-reconcile requires a fresh live selector" in output
