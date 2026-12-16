"""One-shot campaign admission/reconciliation over the existing MJobs selector.

Orca remains the task/worker authority. This module coordinates one bounded
pass; it does not own a scheduler. Production facts (registrations, evidence,
native holds and exact receipts) are supplied by the campaign runtime adapter,
never inferred from worker text.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Literal, Mapping, Protocol

from tools.verification.dependency_admission import (
    DependencyContract,
    DependencyKind,
    DependencyState,
    Evaluation,
    EvaluationContext,
    PinResult,
    ScopeIdentity,
    evaluate_contract,
)
from tools.verification.dependency_admission_store import (
    Conflict,
    DependencyAdmissionStore,
    InvalidProof,
    Intent,
    NotFound,
)
from tools.verification.dependency_admission_orca import (
    AdapterError,
    LaunchSettings,
    OrcaTransport,
    Placement,
    RetainedWorkerFailure,
    StartOutcome,
)
from tools.verification.orca_blocker_report import (
    DEPENDENCY_CLASSES,
    Expected,
    ParsedMessage,
    parse_message,
    parse_retained_failure,
    read_report_file,
)


@dataclass(frozen=True)
class Registration:
    """Trusted, immutable campaign registration for an Orca task.

    ``sender_handle`` is absent only for a newly materialized, pre-authorized
    task before Orca assigns a worker. Existing campaign registrations still
    require the exact configured sender.
    """

    issue_number: int
    task_id: str
    actor_id: str
    sender_handle: str | None
    contract: DependencyContract
    campaign_fingerprint: str
    launch_settings: LaunchSettings
    placement: Placement
    retry_limit: int = 0


@dataclass(frozen=True)
class DeliveryContext:
    """Trusted active-attempt identity and its exact bounded report root."""

    registration: Registration
    expected: Expected
    report_root: Path
    intent_id: str
    attempt_id: str


@dataclass(frozen=True)
class RemediationRule:
    """Coordinator-approved mapping from one blocker to a task or approved plan."""

    blocker_class: str
    dependency_id: str
    target_issue_number: int
    target_task_id: str | None = None
    retry_limit: int = 0
    approved_plan_id: str | None = None


@dataclass(frozen=True, slots=True)
class RemediationMaterializationHold:
    """Bounded runtime response when an approved task plan cannot be created safely."""

    code: str


@dataclass(frozen=True, slots=True)
class VerifiedWorkerDoneWake:
    """Immutable exact worker_done identity authenticated by the campaign runtime."""

    run_id: str
    task_id: str
    dispatch_id: str
    message_id: str
    outcome: Literal["failed", "succeeded"]
    authenticated_ref: str


class WorkerDoneWakeError(ValueError):
    """A callback is unauthenticated, out of scope, or irrelevant to this campaign."""


@dataclass(frozen=True)
class Gates:
    """Fresh host/operator/native gates; all must be observed clear to launch."""

    operator_hold: bool
    native_hold: bool
    host_hold: bool
    policy_hold: bool
    task_dispatch_clear: bool
    source_ref: str

    @property
    def clear(self) -> bool:
        return (self.operator_hold is False and self.native_hold is False
                and self.host_hold is False and self.policy_hold is False
                and self.task_dispatch_clear is True and isinstance(self.source_ref, str)
                and bool(self.source_ref.strip()))


@dataclass(frozen=True)
class SettledFailureReceipt:
    """Authenticated exact Orca receipt proving one dispatch failed and quiesced."""

    run_id: str
    task_id: str
    dispatch_id: str
    observation: str
    authenticated_ref: str


class CampaignRuntime(Protocol):
    """Authenticated integration supplied by the normal MJobs campaign host."""

    store: DependencyAdmissionStore
    transport: OrcaTransport
    run_id: str
    scope: ScopeIdentity
    coordinator_handle: str
    trusted_verifier_ids: frozenset[str]

    def registrations(self, run_id: str) -> tuple[Registration, ...]: ...
    def gates(self, run_id: str, task_id: str) -> Gates: ...
    def evidence(self, registration: Registration) -> EvaluationContext: ...
    def launch(self, registration: Registration, attempt_id: str, *,
               retry_of: str | None = None) -> StartOutcome: ...
    def bind_launch(self, intent_id: str, attempt_id: str, outcome: StartOutcome) -> Intent: ...
    def reconcile_launch(self, intent_id: str, registration: Registration, attempt_id: str) -> Intent: ...
    def settled_failure_receipt(self, run_id: str, task_id: str,
                                dispatch_id: str) -> SettledFailureReceipt | None: ...
    def report_messages(self, run_id: str) -> tuple[Mapping[str, Any] | RetainedWorkerFailure, ...]: ...
    def delivery_context(self, run_id: str, registrations: tuple[Registration, ...],
                         message: Mapping[str, Any] | RetainedWorkerFailure) -> DeliveryContext | None: ...
    def remediation_rules(self) -> tuple[RemediationRule, ...]: ...
    def materialize_remediation(
        self, rule: RemediationRule, source_registration: Registration, unmet_pin: PinResult,
    ) -> Registration | RemediationMaterializationHold:
        """Return only after authenticating the exact approved plan/task receipt.

        Logical actor and placement come from the immutable operator plan;
        issue and project scope come from the approved rule, source registration,
        and this runtime's verified campaign scope. Do not derive these fields
        or a worker sender from Orca task-result data.
        """
        ...
    def verify_worker_done_wake(
        self, run_id: str, task_id: str, dispatch_id: str, message_id: str,
    ) -> VerifiedWorkerDoneWake | None: ...


@dataclass(frozen=True)
class CandidateResult:
    issue_number: int
    task_id: str
    state: str
    reason: str
    intent_id: str | None = None
    attempt_id: str | None = None
    dispatch_id: str | None = None


@dataclass(frozen=True)
class PassResult:
    state: str
    candidates: tuple[CandidateResult, ...]
    reports_ingested: int
    remediations_created: int = 0
    report_conflicts: int = 0


def _identity(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8", "strict")).hexdigest()
    return f"{prefix}-{digest[:40]}"


def _contract_scope_matches(contract: DependencyContract, scope: ScopeIdentity) -> bool:
    # Empty legacy contracts remain compatible, but still pass the separate
    # campaign gate and exact task registration checks.
    return not contract.pins or contract.scope == scope


def _create_mapped_remediation(runtime: CampaignRuntime, rule: RemediationRule,
                               target: Registration, run_id: str):
    remediation_id = _identity("remediation", runtime.scope.campaign_id,
                               rule.dependency_id, target.task_id, target.contract.fingerprint)
    return runtime.store.create_remediation(
        intent_id=remediation_id,
        task_id=target.task_id,
        run_id=run_id,
        campaign_id=runtime.scope.campaign_id,
        prerequisite_key=rule.dependency_id,
        contract_fingerprint=target.contract.fingerprint,
        campaign_fingerprint=target.campaign_fingerprint,
        retry_limit=rule.retry_limit,
    )


def _canonical_pin_fingerprint(registration: Registration, pin_id: str) -> str | None:
    pin = next((item for item in registration.contract.pins if item.id == pin_id), None)
    if pin is None:
        return None
    material = {
        "pin_id": pin.id,
        "kind": getattr(pin.kind, "value", pin.kind),
        "producer_task_id": pin.producer_task_id,
        "producer_actor_id": pin.producer_actor_id,
        "content_sha256": pin.content_sha256,
        "schema_id": pin.schema_id,
        "source_ref": pin.source_ref,
        "depends_on": sorted(pin.depends_on),
        "human_gated": pin.human_gated,
    }
    encoded = json.dumps(material, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _verified_prerequisite_ref(registration: Registration, context: EvaluationContext,
                               evaluation: Evaluation, scope: ScopeIdentity,
                               trusted_verifier_ids: frozenset[str]) -> str | None:
    """Digest current exact verified receipts; empty contracts cannot authorize retries."""
    if evaluation.state != DependencyState.READY or not registration.contract.pins:
        return None
    receipts: list[dict[str, Any]] = []
    for pin in sorted(registration.contract.pins, key=lambda value: value.id):
        fact = context.facts.get(pin.id)
        receipt = context.verifier_results.get(pin.id)
        if (fact is None or receipt is None or fact.state.value != "succeeded"
                or fact.scope != scope or fact.evidence_id != receipt.evidence_id
                or receipt.verified is not True or receipt.verifier_id not in trusted_verifier_ids
                or receipt.contract_fingerprint != registration.contract.fingerprint
                or receipt.producer_task_id != pin.producer_task_id or receipt.scope != scope):
            return None
        receipts.append({
            "pin_id": pin.id,
            "verifier_id": receipt.verifier_id,
            "contract_fingerprint": receipt.contract_fingerprint,
            "producer_task_id": receipt.producer_task_id,
            "evidence_id": receipt.evidence_id,
            "content_sha256": receipt.content_sha256,
            "schema_id": receipt.schema_id,
            "source_ref": receipt.source_ref,
            "scope": [scope.project_id, scope.run_id, scope.campaign_id],
        })
    encoded = json.dumps(receipts, ensure_ascii=True, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def _failed_result_is_bound(events: object, *, attempt_id: str, dispatch_id: str) -> bool:
    if not isinstance(events, (tuple, list)):
        return False
    return any(
        isinstance(event, Mapping)
        and event.get("attempt_id") == attempt_id
        and event.get("event_type") == "WORKER_RESULT"
        and isinstance(event.get("payload"), Mapping)
        and event["payload"].get("result") == "FAILED"
        and event["payload"].get("dispatch_id") == dispatch_id
        for event in events
    )


def _exact_settled_failure(receipt: object, *, run_id: str, task_id: str,
                           dispatch_id: str) -> bool:
    reference = getattr(receipt, "authenticated_ref", None)
    return (
        isinstance(receipt, SettledFailureReceipt)
        and receipt.run_id == run_id
        and receipt.task_id == task_id
        and receipt.dispatch_id == dispatch_id
        and receipt.observation == "FAILED"
        and isinstance(reference, str)
        and bool(reference.strip())
        and len(reference) <= 1900
        and not any(ord(char) < 32 or ord(char) == 127 for char in reference)
    )


def _journal_settled_failure(runtime: CampaignRuntime, intent: Intent,
                             run_id: str) -> SettledFailureReceipt | None:
    """Persist an exact authenticated failed lifecycle before retry or retained evidence."""
    if not intent.attempt_id or not intent.dispatch_id:
        return None
    try:
        receipt = runtime.settled_failure_receipt(run_id, intent.task_id, intent.dispatch_id)
    except Exception:
        return None
    if not _exact_settled_failure(receipt, run_id=run_id, task_id=intent.task_id,
                                  dispatch_id=intent.dispatch_id):
        return None
    try:
        if intent.state != "FAILED":
            intent = runtime.store.record_worker_result(
                intent.intent_id,
                attempt_id=intent.attempt_id,
                dispatch_id=intent.dispatch_id,
                result="FAILED",
                outcome=f"authenticated settled Orca failure: {receipt.authenticated_ref}",
            )
        if (intent.state != "FAILED" or intent.task_id != receipt.task_id
                or intent.run_id != receipt.run_id or intent.attempt_id is None
                or intent.dispatch_id != receipt.dispatch_id):
            return None
        events = runtime.store.events(intent.intent_id, attempt_id=intent.attempt_id)
    except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
        # The write may have committed before an unknown response; only a fresh
        # exact store readback can establish that the lifecycle is durable.
        try:
            intent = runtime.store.get_intent(intent.intent_id)
            events = runtime.store.events(intent.intent_id, attempt_id=intent.attempt_id)
        except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
            return None
        if (intent.state != "FAILED" or intent.task_id != receipt.task_id
                or intent.run_id != receipt.run_id or intent.attempt_id is None
                or intent.dispatch_id != receipt.dispatch_id):
            return None
    if not _failed_result_is_bound(events, attempt_id=intent.attempt_id,
                                   dispatch_id=receipt.dispatch_id):
        return None
    return receipt


def _validated_retry_predecessor(
    store: DependencyAdmissionStore,
    intent: Intent,
    *,
    retry_dispatch_id: str,
    run_id: str,
    scope: ScopeIdentity,
) -> bool:
    """Check the store's immutable retry authorization and failed result event."""
    try:
        events = store.events(intent.intent_id)
    except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
        return False
    if not isinstance(events, (tuple, list)):
        return False
    for authorization in events:
        payload = authorization.get("payload") if isinstance(authorization, Mapping) else None
        if (not isinstance(authorization, Mapping)
                or authorization.get("event_type") != "SETTLED_FAILURE_RETRY_AUTHORIZED"
                or not isinstance(payload, Mapping)
                or payload.get("failed_dispatch_id") != retry_dispatch_id
                or payload.get("task_id") != intent.task_id
                or payload.get("run_id") != run_id
                or payload.get("campaign_id") != scope.campaign_id
                or payload.get("contract_fingerprint") != intent.contract_fingerprint
                or payload.get("campaign_fingerprint") != intent.campaign_fingerprint):
            continue
        prior_attempt_id = authorization.get("attempt_id")
        if not isinstance(prior_attempt_id, str) or not prior_attempt_id:
            continue
        try:
            prior_events = store.events(intent.intent_id, attempt_id=prior_attempt_id)
        except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
            return False
        if _failed_result_is_bound(prior_events, attempt_id=prior_attempt_id,
                                   dispatch_id=retry_dispatch_id):
            return True
    return False


def _registered_failed_intent(
    runtime: CampaignRuntime,
    registration: Registration,
    run_id: str,
    remediation_map: Mapping[tuple[str, str], RemediationRule],
) -> Intent | None:
    """Admit a failed Orca task only when one exact durable attempt owns it."""
    intent_ids = {_identity("intent", run_id, registration.task_id,
                            runtime.scope.campaign_id, registration.contract.fingerprint)}
    for rule in remediation_map.values():
        if ((rule.target_task_id is None or rule.target_task_id == registration.task_id)
                and rule.target_issue_number == registration.issue_number):
            intent_ids.add(_identity("remediation", runtime.scope.campaign_id,
                                     rule.dependency_id, registration.task_id,
                                     registration.contract.fingerprint))
    matches: list[Intent] = []
    for intent_id in sorted(intent_ids):
        try:
            intent = runtime.store.get_intent(intent_id)
        except (KeyError, NotFound):
            continue
        except Exception:
            return None
        if (intent.intent_id != intent_id or intent.task_id != registration.task_id
                or intent.run_id != run_id or intent.campaign_id != runtime.scope.campaign_id
                or intent.contract_fingerprint != registration.contract.fingerprint
                or intent.campaign_fingerprint != registration.campaign_fingerprint):
            continue
        if (intent.state in {"CLAIMED", "DISPATCHED", "UNKNOWN"}
                and isinstance(intent.attempt_id, str) and intent.attempt_id
                and isinstance(intent.dispatch_id, str) and intent.dispatch_id):
            if (intent.retry_of_dispatch_id is not None
                    and not _validated_retry_predecessor(
                        runtime.store, intent,
                        retry_dispatch_id=intent.retry_of_dispatch_id,
                        run_id=run_id, scope=runtime.scope)):
                continue
            matches.append(intent)
            continue
        if (intent.state == "FAILED"
                and isinstance(intent.attempt_id, str) and intent.attempt_id
                and isinstance(intent.dispatch_id, str) and intent.dispatch_id):
            try:
                failed_events = runtime.store.events(intent_id, attempt_id=intent.attempt_id)
            except Exception:
                return None
            if not _failed_result_is_bound(failed_events, attempt_id=intent.attempt_id,
                                           dispatch_id=intent.dispatch_id):
                continue
            if (intent.retry_of_dispatch_id is not None
                    and not _validated_retry_predecessor(
                        runtime.store, intent,
                        retry_dispatch_id=intent.retry_of_dispatch_id,
                        run_id=run_id, scope=runtime.scope)):
                continue
            matches.append(intent)
            continue
        if (intent.state == "PENDING" and intent.retry_of_dispatch_id
                and intent.attempt_id is None and intent.dispatch_id is None
                and 0 < intent.retry_count <= intent.retry_limit
                and _validated_retry_predecessor(
                    runtime.store, intent,
                    retry_dispatch_id=intent.retry_of_dispatch_id,
                    run_id=run_id, scope=runtime.scope)):
            matches.append(intent)
    return matches[0] if len(matches) == 1 else None


def reconcile_once(
    *,
    runtime: CampaignRuntime,
    run_id: str,
    eligible_issue_numbers: frozenset[int] | tuple[int, ...],
) -> PassResult:
    """Reconcile delivery and admit only selector-eligible, fully gated tasks.

    A task registration is immutable campaign input. The selector supplies the
    only issue eligibility set. Unknown store/API outcomes remain held and are
    never retried by absence or by a later pass.
    """
    if not isinstance(eligible_issue_numbers, (frozenset, tuple)) or any(
        type(number) is not int or number < 1 for number in eligible_issue_numbers
    ) or len(set(eligible_issue_numbers)) != len(eligible_issue_numbers):
        raise ValueError("eligibility must be a unique tuple or frozen set of positive issue numbers")
    snapshot = runtime.transport.list_tasks(run_id)
    if snapshot.run_id != run_id or runtime.scope.run_id != run_id:
        raise ValueError("Orca task snapshot differs from campaign run")
    if snapshot.legacy_read_only:
        return PassResult("READ_ONLY", (), 0)
    registrations = runtime.registrations(run_id)
    by_task: dict[str, Registration] = {}
    by_issue: dict[int, Registration] = {}
    for reg in registrations:
        if (not isinstance(reg, Registration) or not isinstance(reg.contract, DependencyContract)
                or not isinstance(reg.task_id, str) or not reg.task_id
                or reg.task_id in by_task
                or type(reg.issue_number) is not int or reg.issue_number < 1
                or reg.issue_number in by_issue or type(reg.retry_limit) is not int
                or not 0 <= reg.retry_limit <= 20
                or not isinstance(reg.actor_id, str) or not reg.actor_id.strip()
                or not isinstance(reg.sender_handle, str) or not reg.sender_handle.strip()
                or not isinstance(reg.launch_settings, LaunchSettings)
                or not isinstance(reg.placement, Placement)
                or not isinstance(reg.campaign_fingerprint, str)
                or len(reg.campaign_fingerprint) != 64
                or any(ch not in "0123456789abcdef" for ch in reg.campaign_fingerprint)):
            raise ValueError("campaign registrations are malformed or duplicated")
        if not _contract_scope_matches(reg.contract, runtime.scope):
            raise ValueError("registered dependency contract has a different campaign scope")
        by_task[reg.task_id] = reg
        by_issue[reg.issue_number] = reg
    task_rows = {row.get("id"): row for row in snapshot.tasks if isinstance(row, Mapping)}
    selector_order = (eligible_issue_numbers if isinstance(eligible_issue_numbers, tuple)
                      else tuple(sorted(eligible_issue_numbers)))
    selector_rank = {number: index for index, number in enumerate(selector_order)}

    # Ingest only inbox messages bound to an already registered task. The
    # runtime authenticates Orca envelope metadata and any reportPath content;
    # worker-provided claims are persisted as inert events, never as proof.
    ingested = 0
    remediations_created = 0
    report_conflicts = 0
    report_conflict_tasks: set[str] = set()
    remediation_map: dict[tuple[str, str], RemediationRule] = {}
    remediation_intents_by_task: dict[str, Intent] = {}
    current_unmet_consumers_by_task: dict[str, set[str]] = {}
    obsolete_pending_remediation_tasks: set[str] = set()
    remediation_targets: set[str] = set()
    remediation_conflict_tasks: set[str] = set()
    materialization_cache: dict[tuple[str, str, str, str, str], Registration | RemediationMaterializationHold] = {}
    materialized_targets: set[str] = set()
    materialization_results: dict[int, CandidateResult] = {}
    try:
        rules = runtime.remediation_rules()
    except Exception:
        rules = ()
        report_conflicts += 1
    for rule in sorted((rule for rule in rules if isinstance(rule, RemediationRule)),
                       key=lambda value: (value.blocker_class, value.dependency_id,
                                          value.target_issue_number,
                                          value.target_task_id or "",
                                          value.approved_plan_id or "")):
        key = (rule.blocker_class, rule.dependency_id)
        target = by_issue.get(rule.target_issue_number)
        plan_id = rule.approved_plan_id
        valid_plan = (plan_id is None or
                      (isinstance(plan_id, str) and bool(plan_id.strip()) and len(plan_id) <= 200))
        if (key in remediation_map or type(rule.retry_limit) is not int
                or not 0 <= rule.retry_limit <= 20
                or rule.blocker_class not in DEPENDENCY_CLASSES
                or not isinstance(rule.dependency_id, str) or not rule.dependency_id
                or type(rule.target_issue_number) is not int or rule.target_issue_number < 1
                or (rule.target_task_id is not None
                    and (not isinstance(rule.target_task_id, str) or not rule.target_task_id))
                or not valid_plan
                or (rule.target_task_id is None and plan_id is None)
                or (target is not None and rule.target_task_id is not None
                    and target.task_id != rule.target_task_id)
                or (target is None and plan_id is None)):
            report_conflicts += 1
            continue
        target_key = rule.target_task_id or f"plan:{plan_id}"
        if target_key in remediation_targets:
            report_conflicts += 1
            if rule.target_task_id is not None:
                remediation_conflict_tasks.add(rule.target_task_id)
            continue
        remediation_targets.add(target_key)
        remediation_map[key] = rule
        if target is not None and rule.target_issue_number in eligible_issue_numbers:
            remediation_id = _identity("remediation", runtime.scope.campaign_id,
                                       rule.dependency_id, target.task_id, target.contract.fingerprint)
            try:
                existing_remediation = runtime.store.get_intent(remediation_id)
            except (KeyError, NotFound):
                pass
            except Exception:
                report_conflicts += 1
                remediation_conflict_tasks.add(target.task_id)
            else:
                # Never revive an obsolete PENDING obligation. In-flight
                # ownership remains visible for reconciliation and is not
                # replaced by a fresh claim.
                if existing_remediation.state != "PENDING":
                    remediation_intents_by_task[target.task_id] = existing_remediation
                else:
                    obsolete_pending_remediation_tasks.add(target.task_id)
    if any(not isinstance(rule, RemediationRule) for rule in rules):
        report_conflicts += 1
    planned_target_issues = {
        rule.target_issue_number for rule in remediation_map.values()
        if rule.approved_plan_id is not None
        and (by_issue.get(rule.target_issue_number) is None
             or task_rows.get(by_issue[rule.target_issue_number].task_id) is None)
    }

    def create_remediation_for(rule: RemediationRule, source: Registration,
                               unmet_pin: PinResult) -> tuple[Intent, bool] | None:
        nonlocal remediations_created, report_conflicts
        target = (by_task.get(rule.target_task_id) if rule.target_task_id
                  else by_issue.get(rule.target_issue_number))
        if rule.approved_plan_id is not None:
            pin_fingerprint = _canonical_pin_fingerprint(source, unmet_pin.pin_id)
            if pin_fingerprint is None:
                return None
            expected_pin = next((pin for pin in source.contract.pins
                                 if pin.id == unmet_pin.pin_id), None)
            if expected_pin is None:
                return None
            cache_key = (rule.approved_plan_id, runtime.scope.run_id,
                         runtime.scope.project_id, runtime.scope.campaign_id, pin_fingerprint)
            try:
                gates = runtime.gates(run_id, source.task_id)
            except Exception:
                materialization_results.setdefault(rule.target_issue_number, CandidateResult(
                    rule.target_issue_number, rule.target_task_id or "", "HELD_REMEDIATION_PLAN",
                    "approved remediation plan is held by current runtime checks"))
                return None
            if not isinstance(gates, Gates) or not gates.clear:
                materialization_results.setdefault(rule.target_issue_number, CandidateResult(
                    rule.target_issue_number, rule.target_task_id or "", "HELD_REMEDIATION_PLAN",
                    "approved remediation plan is held by current runtime checks"))
                return None
            materialized = materialization_cache.get(cache_key)
            if materialized is None:
                try:
                    materialized = runtime.materialize_remediation(rule, source, unmet_pin)
                except Exception:
                    materialized = RemediationMaterializationHold("plan_readback_unavailable")
                if not isinstance(materialized, (Registration, RemediationMaterializationHold)):
                    materialized = RemediationMaterializationHold("invalid_plan_receipt")
                if isinstance(materialized, Registration):
                    expected = by_task.get(rule.target_task_id) if rule.target_task_id else None
                    task_id_is_valid = (
                        isinstance(materialized.task_id, str) and bool(materialized.task_id.strip())
                    )
                    new_unassigned_plan_task = (
                        rule.approved_plan_id is not None
                        and task_id_is_valid
                        and materialized.task_id not in by_task
                        and task_rows.get(materialized.task_id) is None
                    )
                    sender_is_valid = (
                        isinstance(materialized.sender_handle, str)
                        and bool(materialized.sender_handle.strip())
                    ) or (materialized.sender_handle is None and new_unassigned_plan_task)
                    if (not task_id_is_valid
                            or materialized.issue_number != rule.target_issue_number
                            or (rule.target_task_id is not None
                                and materialized.task_id != rule.target_task_id)
                            or (expected is not None and materialized != expected)
                            or not _contract_scope_matches(materialized.contract, runtime.scope)
                            or materialized.campaign_fingerprint != source.campaign_fingerprint
                            or not isinstance(materialized.launch_settings, LaunchSettings)
                            or not isinstance(materialized.placement, Placement)
                            or not isinstance(materialized.actor_id, str) or not materialized.actor_id.strip()
                            or not sender_is_valid
                            or (new_unassigned_plan_task
                                and materialized.contract.scope != runtime.scope)
                            or (expected_pin.kind == DependencyKind.PRODUCER_TASK
                                and (materialized.task_id != expected_pin.producer_task_id
                                     or materialized.actor_id != expected_pin.producer_actor_id))):
                        materialized = RemediationMaterializationHold("plan_registration_mismatch")
                    else:
                        current_issue = by_issue.get(materialized.issue_number)
                        current_task = by_task.get(materialized.task_id)
                        if ((current_issue is not None and current_issue.task_id != materialized.task_id)
                                or (current_task is not None and current_task != materialized)):
                            materialized = RemediationMaterializationHold("plan_registration_conflict")
                    if isinstance(materialized, Registration) and task_rows.get(materialized.task_id) is None:
                        try:
                            fresh = runtime.transport.reconcile_task(run_id, materialized.task_id)
                        except Exception:
                            fresh = None
                        if (fresh is None
                                or getattr(fresh, "run_id", None) != run_id
                                or getattr(fresh, "task_id", None) != materialized.task_id
                                or getattr(fresh, "task_status", None) != "ready"
                                or getattr(fresh, "verdict", None) != "absent"
                                or getattr(fresh, "quiescent", None) is not True
                                or getattr(fresh, "needs_intervention", None) is not False
                                # Reconciliation's authoritative no-dispatch shape is an
                                # explicit empty tuple plus no retry candidate. Some newer
                                # readbacks also expose dispatch_id directly; when present it
                                # must explicitly be None.
                                or not isinstance(getattr(fresh, "dispatches", None), tuple)
                                or fresh.dispatches != ()
                                or getattr(fresh, "retry_candidate", object()) is not None
                                or (hasattr(fresh, "dispatch_id")
                                    and getattr(fresh, "dispatch_id") is not None)):
                            materialized = RemediationMaterializationHold("task_readback_unavailable")
                        elif materialized.sender_handle is None:
                            # The exact run/task readback above proves a newly
                            # created task is ready and unassigned. Use only its
                            # trusted status for this pass's ordinary durable
                            # admission; never infer registration fields from it.
                            task_rows[materialized.task_id] = {
                                "id": materialized.task_id,
                                "status": fresh.task_status,
                            }
                    if isinstance(materialized, Registration):
                        if rule.target_issue_number not in eligible_issue_numbers:
                            materialized = RemediationMaterializationHold("target_not_selector_eligible")
                        else:
                            by_issue[materialized.issue_number] = materialized
                            by_task[materialized.task_id] = materialized
                materialization_cache[cache_key] = materialized
            if isinstance(materialized, RemediationMaterializationHold):
                materialization_results.setdefault(rule.target_issue_number, CandidateResult(
                    rule.target_issue_number, rule.target_task_id or "", "HELD_REMEDIATION_PLAN",
                    "approved remediation plan is held by current runtime checks"))
                return None
            target = materialized
            if task_rows.get(target.task_id) is None:
                materialized_targets.add(target.task_id)
        elif target is None or task_rows.get(target.task_id) is None:
            return None
        if target is None or target.task_id == source.task_id:
            return None
        try:
            intent, created = _create_mapped_remediation(runtime, rule, target, run_id)
        except Exception:
            remediation_conflict_tasks.add(target.task_id)
            report_conflicts += 1
            materialization_results.setdefault(rule.target_issue_number, CandidateResult(
                rule.target_issue_number, rule.target_task_id or "", "HELD_REMEDIATION_PLAN",
                "durable remediation reservation is unavailable"))
            return None
        remediation_intents_by_task[target.task_id] = intent
        obsolete_pending_remediation_tasks.discard(target.task_id)
        remediations_created += int(created)
        if target.task_id in materialized_targets:
            materialization_results[rule.target_issue_number] = CandidateResult(
                rule.target_issue_number, target.task_id, "MATERIALIZED",
                "approved remediation task was registered; admission awaits a fresh run snapshot",
                intent.intent_id)
        return intent, created

    def hold_plan_for_registration(registration: Registration, reason: str) -> None:
        pin_ids = {pin.id for pin in registration.contract.pins}
        for rule in remediation_map.values():
            if (rule.approved_plan_id is not None
                    and rule.dependency_id in pin_ids
                    and rule.target_issue_number in eligible_issue_numbers):
                materialization_results.setdefault(rule.target_issue_number, CandidateResult(
                    rule.target_issue_number, rule.target_task_id or "", "HELD_REMEDIATION_PLAN", reason))

    issues_for_task = {reg.task_id: reg.issue_number for reg in registrations}
    try:
        inbox_rows = runtime.report_messages(run_id)
    except Exception:
        inbox_rows = ()
        report_conflicts += 1
    failure_receipts: dict[tuple[str, str, str], SettledFailureReceipt | None] = {}
    failure_readback_hold_tasks: set[str] = set()

    def ensure_failed_lifecycle(intent: Intent) -> SettledFailureReceipt | None:
        if not intent.attempt_id or not intent.dispatch_id:
            return None
        key = (intent.intent_id, intent.attempt_id, intent.dispatch_id)
        if key not in failure_receipts:
            failure_receipts[key] = _journal_settled_failure(runtime, intent, run_id)
        return failure_receipts[key]

    for message in inbox_rows:
        # Runtime lookup binds either the inbox row or typed retained receipt to
        # a stored attempt; parser checks then validate the carrier's identities.
        # Raw worker-supplied task/dispatch text never selects the retained route.
        retained = isinstance(message, RetainedWorkerFailure)
        if not retained and not isinstance(message, Mapping):
            continue
        try:
            delivery = runtime.delivery_context(run_id, registrations, message)
        except Exception:
            continue
        if delivery is None or delivery.registration not in registrations:
            continue
        expected = delivery.expected
        if (expected.run_id != run_id or expected.task_id != delivery.registration.task_id
                or expected.coordinator_handle != f"run:{run_id}"
                or expected.dispatch_id is None):
            continue
        try:
            active_intent = runtime.store.get_intent(delivery.intent_id)
        except (KeyError, NotFound, ValueError, sqlite3.Error):
            continue
        if (active_intent.task_id != delivery.registration.task_id
                or active_intent.run_id != run_id
                or active_intent.campaign_id != runtime.scope.campaign_id
                or active_intent.attempt_id != delivery.attempt_id
                or active_intent.dispatch_id != expected.dispatch_id):
            continue
        active_state = active_intent.state in {"CLAIMED", "DISPATCHED", "UNKNOWN"}
        failed_with_result = False
        if active_intent.state == "FAILED" and isinstance(active_intent.attempt_id, str):
            try:
                failed_with_result = _failed_result_is_bound(
                    runtime.store.events(delivery.intent_id, attempt_id=delivery.attempt_id),
                    attempt_id=delivery.attempt_id, dispatch_id=expected.dispatch_id)
            except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
                failed_with_result = False
        if not active_state and not failed_with_result:
            continue
        if retained or active_state:
            failure_receipt = ensure_failed_lifecycle(active_intent)
            if failure_receipt is None:
                failure_readback_hold_tasks.add(delivery.registration.task_id)
                if retained:
                    continue
            if failure_receipt is not None:
                try:
                    active_intent = runtime.store.get_intent(delivery.intent_id)
                except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
                    continue
                failed_with_result = active_intent.state == "FAILED"
                active_state = False
        if not active_state and not failed_with_result:
            continue
        try:
            read_report = lambda report_path, root=delivery.report_root: read_report_file(report_path, root)
            if retained:
                if (message.run_id != run_id
                        or message.task_id != delivery.registration.task_id
                        or message.dispatch_id != expected.dispatch_id
                        or not isinstance(message.report_path, str) or not message.report_path):
                    continue
                parsed = parse_retained_failure(
                    run_id=message.run_id,
                    task_id=message.task_id,
                    dispatch_id=message.dispatch_id,
                    message_id=message.message_id,
                    reported_by=message.reported_by,
                    report_path=message.report_path,
                    expected=expected,
                    read_report=read_report,
                )
            else:
                parsed = parse_message(message, expected, read_report=read_report)
        except (ValueError, OSError):
            continue
        if (parsed.kind != "blocker_report"
                or parsed.transport not in {"report_path", "retained_report_path"}
                or parsed.report is None or parsed.evidence_verified or parsed.authorizes_remediation):
            continue
        payload = {
            "schema_version": 1,
            "run_id": active_intent.run_id,
            "message_id": parsed.identity.message_id,
            "dispatch_id": active_intent.dispatch_id,
            "task_id": active_intent.task_id,
            "campaign_id": active_intent.campaign_id,
            "contract_fingerprint": active_intent.contract_fingerprint,
            "campaign_fingerprint": active_intent.campaign_fingerprint,
            "class": parsed.report.cls,
            "missing_dependencies": list(parsed.report.missing_dependencies),
            "evidence_refs": [list(item) for item in parsed.report.evidence_refs],
            "recommended_action": parsed.report.recommended_action,
            "summary": parsed.report.summary,
            # Carrier and sequence are intentionally omitted from the durable
            # identity payload so live and retained reports share one event.
            "transport": "report_path",
            "evidence_verified": False,
            "authorizes_remediation": False,
        }
        try:
            existing_events = runtime.store.events(delivery.intent_id, attempt_id=delivery.attempt_id)
        except (Conflict, InvalidProof, NotFound, ValueError, OSError, TimeoutError, sqlite3.Error):
            report_conflicts += 1
            report_conflict_tasks.add(delivery.registration.task_id)
            continue
        prior = next((event for event in existing_events
                      if isinstance(event, Mapping) and event.get("event_id") == parsed.identity.key), None)
        if prior is not None:
            prior_payload = prior.get("payload")
            if (prior.get("event_type") == "ORCA_BLOCKER_REPORT"
                    and isinstance(prior_payload, Mapping)
                    and {key: value for key, value in prior_payload.items()
                         if key not in {"sequence", "transport"}}
                    == {key: value for key, value in payload.items()
                        if key not in {"sequence", "transport"}}):
                continue
            report_conflicts += 1
            report_conflict_tasks.add(delivery.registration.task_id)
            continue
        try:
            new_event = runtime.store.record_event(
                delivery.intent_id,
                attempt_id=delivery.attempt_id,
                event_id=parsed.identity.key,
                event_type="ORCA_BLOCKER_REPORT",
                payload=payload,
            )
        except (Conflict, InvalidProof):
            report_conflicts += 1
            report_conflict_tasks.add(delivery.registration.task_id)
            continue
        ingested += int(new_event)

    # Rebuild remediation obligations from the durable journal, not from the
    # bounded live inbox. This also retries a failed remediation insert after
    # its source event committed and survives restart/aged-out mail.
    report_obligations: list[tuple[Registration, Mapping[str, Any], str]] = []
    for source in sorted(registrations, key=lambda item: (item.issue_number, item.task_id)):
        possible_intents = {_identity("intent", run_id, source.task_id,
                                      runtime.scope.campaign_id, source.contract.fingerprint)}
        for rule in remediation_map.values():
            if ((rule.target_task_id is None or rule.target_task_id == source.task_id)
                    and rule.target_issue_number == source.issue_number):
                possible_intents.add(_identity("remediation", runtime.scope.campaign_id,
                                                rule.dependency_id, source.task_id,
                                                source.contract.fingerprint))
        for source_intent_id in sorted(possible_intents):
            try:
                source_intent = runtime.store.get_intent(source_intent_id)
            except (KeyError, NotFound):
                continue
            except Exception:
                report_conflicts += 1
                report_conflict_tasks.add(source.task_id)
                continue
            try:
                events = runtime.store.events(source_intent_id)
                if not isinstance(events, (tuple, list)):
                    raise ValueError("durable event journal is malformed")
            except Exception:
                report_conflicts += 1
                report_conflict_tasks.add(source.task_id)
                continue
            if (source_intent.task_id != source.task_id or source_intent.run_id != run_id
                    or source_intent.campaign_id != runtime.scope.campaign_id
                    or source_intent.contract_fingerprint != source.contract.fingerprint):
                report_conflicts += 1
                report_conflict_tasks.add(source.task_id)
                continue
            pin_ids = {pin.id for pin in source.contract.pins}
            for event in events:
                if not isinstance(event, Mapping):
                    report_conflicts += 1
                    report_conflict_tasks.add(source.task_id)
                    continue
                if event.get("event_type") != "ORCA_BLOCKER_REPORT":
                    continue
                payload = event.get("payload")
                if not isinstance(payload, Mapping) or payload.get("schema_version") != 1:
                    report_conflicts += 1
                    report_conflict_tasks.add(source.task_id)
                    continue
                # Known old events are historical once their source attempt has
                # moved on. They cannot re-authorize work in a later attempt.
                current_attempt = (
                    event.get("attempt_id") == source_intent.attempt_id
                    and payload.get("dispatch_id") == source_intent.dispatch_id
                )
                current_active = source_intent.state in {"CLAIMED", "DISPATCHED", "UNKNOWN"}
                current_failed = (
                    source_intent.state == "FAILED"
                    and isinstance(source_intent.attempt_id, str)
                    and isinstance(source_intent.dispatch_id, str)
                    and _failed_result_is_bound(events, attempt_id=source_intent.attempt_id,
                                                dispatch_id=source_intent.dispatch_id)
                )
                if not current_attempt or not (current_active or current_failed):
                    continue
                if (payload.get("run_id") != run_id or payload.get("task_id") != source.task_id
                        or payload.get("evidence_verified") is not False
                        or payload.get("authorizes_remediation") is not False
                        or payload.get("transport") != "report_path"
                        or payload.get("class") not in DEPENDENCY_CLASSES
                        or not isinstance(payload.get("missing_dependencies"), list)
                        or any(not isinstance(dep, str) or dep not in pin_ids
                               for dep in payload.get("missing_dependencies", []))):
                    report_conflicts += 1
                    report_conflict_tasks.add(source.task_id)
                    continue
                report_obligations.append((source, payload, event.get("attempt_id")))

    report_obligations.sort(key=lambda item: (
        selector_rank.get(item[0].issue_number, len(selector_order)),
        item[1].get("sequence", 0) if type(item[1].get("sequence", 0)) is int else 0,
        str(item[1].get("message_id", "")),
    ))
    for source, payload, _attempt_id in report_obligations:
        # A journal entry is an obligation to re-check, not proof that a
        # prerequisite is still missing. Use only the current trusted context.
        try:
            context = runtime.evidence(source)
            if (not isinstance(context, EvaluationContext) or context.scope != runtime.scope
                    or context.trusted_verifier_ids != runtime.trusted_verifier_ids):
                raise ValueError("untrusted current evidence")
            current = evaluate_contract(source.contract, context)
        except Exception:
            report_conflicts += 1
            report_conflict_tasks.add(source.task_id)
            continue
        if current.state == DependencyState.READY:
            continue
        for dependency_id in sorted(set(payload["missing_dependencies"])):
            pin_result = next((pin for pin in current.pins if pin.pin_id == dependency_id), None)
            expected_class = {
                DependencyState.PENDING: "temporary_missing_evidence",
                DependencyState.INVALID: "invalid_evidence",
                DependencyState.CONFLICT: "invalid_evidence",
                DependencyState.PERMANENT: "permanent_missing_evidence",
            }.get(pin_result.state) if pin_result is not None else None
            if expected_class != payload.get("class"):
                continue
            rule = remediation_map.get((payload["class"], dependency_id))
            if rule is None or rule.target_issue_number not in eligible_issue_numbers:
                continue
            if rule.target_issue_number not in issues_for_task.values() and rule.approved_plan_id is None:
                continue
            create_remediation_for(rule, source, pin_result)

    results: list[CandidateResult] = []
    # Assess the entire selector result before any launch. This lets a missing
    # graph prerequisite create its uniquely mapped durable remediation intent
    # before another ready task can start.
    ready_candidates: dict[int, tuple[Registration, Evaluation, EvaluationContext]] = {}
    failed_task_intents: dict[str, Intent] = {}
    graph_remediation_class = {
        DependencyState.PENDING: "temporary_missing_evidence",
        DependencyState.INVALID: "invalid_evidence",
        DependencyState.CONFLICT: "invalid_evidence",
        DependencyState.PERMANENT: "permanent_missing_evidence",
    }
    for issue_number in selector_order:
        reg = by_issue.get(issue_number)
        if reg is None:
            if any(rule.target_issue_number == issue_number and rule.approved_plan_id is not None
                   for rule in remediation_map.values()):
                continue
            results.append(CandidateResult(issue_number, "", "BLOCKED_REGISTRATION",
                                           "no exact registered Orca task mapping"))
            continue
        task = task_rows.get(reg.task_id)
        if task is None:
            plan_rule = next((rule for rule in remediation_map.values()
                              if rule.target_issue_number == issue_number
                              and (rule.target_task_id is None or rule.target_task_id == reg.task_id)
                              and rule.approved_plan_id is not None), None)
            if plan_rule is not None:
                continue
            results.append(CandidateResult(issue_number, reg.task_id, "BLOCKED_TASK",
                                           "registered task is absent from the complete Orca run snapshot"))
            continue
        task_status = task.get("status")
        if reg.task_id in failure_readback_hold_tasks:
            results.append(CandidateResult(
                issue_number, reg.task_id, "HELD_RETRY_READBACK",
                "exact settled-failure readback is unavailable; task remains held"))
            continue
        if task_status == "failed":
            failed_intent = _registered_failed_intent(
                runtime, reg, run_id, remediation_map)
            if failed_intent is None:
                results.append(CandidateResult(
                    issue_number, reg.task_id, "BLOCKED_FAILED_TASK",
                    "failed Orca task has no unique scoped durable failed attempt or validated retry lineage"))
                continue
            if failed_intent.state in {"CLAIMED", "DISPATCHED"}:
                # A task-list FAILED status only triggers exact readback. Persist
                # a lifecycle result solely from the authenticated bound receipt.
                failure_receipt = ensure_failed_lifecycle(failed_intent)
                if failure_receipt is None:
                    results.append(CandidateResult(
                        issue_number, reg.task_id, "HELD_RETRY_READBACK",
                        "exact settled-failure readback is unavailable; no retry was authorized",
                        failed_intent.intent_id, failed_intent.attempt_id,
                        failed_intent.dispatch_id))
                    continue
                try:
                    failed_intent = runtime.store.get_intent(failed_intent.intent_id)
                except (Conflict, InvalidProof, NotFound, ValueError, OSError,
                        TimeoutError, sqlite3.Error):
                    results.append(CandidateResult(
                        issue_number, reg.task_id, "HELD_RETRY_READBACK",
                        "failed lifecycle was journaled but its exact store readback failed",
                        failed_intent.intent_id, failed_intent.attempt_id,
                        failed_intent.dispatch_id))
                    continue
            failed_task_intents[reg.task_id] = failed_intent
        elif task_status != "ready":
            results.append(CandidateResult(issue_number, reg.task_id, "BLOCKED_TASK",
                                           "Orca task is not ready"))
            continue
        if reg.task_id in report_conflict_tasks:
            results.append(CandidateResult(issue_number, reg.task_id, "HELD_REPORT_CONFLICT",
                                           "authenticated message replay changed normalized payload"))
            continue
        if reg.task_id in remediation_conflict_tasks:
            results.append(CandidateResult(issue_number, reg.task_id, "HELD_REMEDIATION_CONFLICT",
                                           "approved remediation intent conflicted in the durable store"))
            continue
        try:
            gates = runtime.gates(run_id, reg.task_id)
        except Exception:
            hold_plan_for_registration(reg, "approved remediation plan is held by current runtime checks")
            results.append(CandidateResult(issue_number, reg.task_id, "HELD_GATE_SOURCE",
                                           "fresh policy, host, operator or native gate readback failed"))
            continue
        if not isinstance(gates, Gates) or not gates.clear:
            hold_plan_for_registration(reg, "approved remediation plan is held by current runtime checks")
            results.append(CandidateResult(issue_number, reg.task_id, "HELD",
                                           "operator, native, host or gate-source hold"))
            continue
        try:
            context = runtime.evidence(reg)
        except Exception:
            hold_plan_for_registration(reg, "approved remediation plan is held by current trusted evidence")
            results.append(CandidateResult(issue_number, reg.task_id, "BLOCKED_EVIDENCE",
                                           "trusted evidence source did not verify this registered contract"))
            continue
        if (not isinstance(context, EvaluationContext)
                or context.scope != runtime.scope
                or context.trusted_verifier_ids != runtime.trusted_verifier_ids):
            hold_plan_for_registration(reg, "approved remediation plan is held by current trusted evidence")
            results.append(CandidateResult(issue_number, reg.task_id, "BLOCKED_EVIDENCE",
                                           "evidence adapter identity or scope is not trusted"))
            continue
        evaluation = evaluate_contract(reg.contract, context)
        if evaluation.state != DependencyState.READY:
            results.append(CandidateResult(issue_number, reg.task_id, evaluation.state.value,
                                           "; ".join(pin.reason for pin in evaluation.pins)))
            # Dependency evidence itself is sufficient to request only an
            # explicitly mapped in-scope remediation. It does not require a
            # failed worker or authorize an unmapped target.
            for pin_result in sorted(evaluation.pins, key=lambda item: item.pin_id):
                blocker_class = graph_remediation_class.get(pin_result.state)
                rule = remediation_map.get((blocker_class, pin_result.pin_id)) if blocker_class else None
                if rule is None or rule.target_issue_number not in eligible_issue_numbers:
                    continue
                if (rule.target_issue_number not in issues_for_task.values()
                        and rule.approved_plan_id is None):
                    continue
                remediation = create_remediation_for(rule, reg, pin_result)
                if remediation is not None:
                    intent, _created = remediation
                    current_unmet_consumers_by_task.setdefault(intent.task_id, set()).add(reg.task_id)
            continue

        ready_candidates[issue_number] = (reg, evaluation, context)

    # The full eligible set is processed, with mapped remediation work ahead
    # of ordinary ready candidates and the selector's priority preserved.
    def launch_order_key(issue_number: int) -> tuple[int, int, int]:
        registration = by_issue.get(issue_number)
        task_id = registration.task_id if registration is not None else None
        has_remediation = task_id is not None and task_id in remediation_intents_by_task
        candidate_is_safe = (
            has_remediation
            and issue_number in ready_candidates
            and task_id not in report_conflict_tasks
            and task_id not in remediation_conflict_tasks
        )
        consumer_count = (len(current_unmet_consumers_by_task.get(task_id, ()))
                          if candidate_is_safe else 0)
        # Preserve the existing remediation-before-ordinary tier; among mapped
        # targets prefer those serving more distinct current unmet consumers.
        # The original selector rank remains the deterministic tie breaker.
        return (0 if has_remediation else 1, -consumer_count, selector_rank[issue_number])

    ordered_issues = tuple(sorted(selector_order, key=launch_order_key))
    for issue_number in ordered_issues:
        candidate = ready_candidates.get(issue_number)
        if candidate is None:
            continue
        reg, evaluation, context = candidate
        if reg.task_id in report_conflict_tasks:
            results.append(CandidateResult(issue_number, reg.task_id, "HELD_REPORT_CONFLICT",
                                           "authenticated message replay changed normalized payload"))
            continue
        if reg.task_id in remediation_conflict_tasks:
            results.append(CandidateResult(issue_number, reg.task_id, "HELD_REMEDIATION_CONFLICT",
                                           "approved remediation intent conflicted in the durable store"))
            continue
        if (reg.task_id in obsolete_pending_remediation_tasks
                and reg.task_id not in remediation_intents_by_task):
            results.append(CandidateResult(issue_number, reg.task_id, "HELD_OBSOLETE_REMEDIATION",
                                           "pending remediation has no current verified blocker obligation"))
            continue

        intent_id = _identity("intent", run_id, reg.task_id, runtime.scope.campaign_id,
                              evaluation.contract_fingerprint)
        remediation_intent = remediation_intents_by_task.get(reg.task_id)
        failed_intent = failed_task_intents.get(reg.task_id)
        if failed_intent is not None:
            intent = failed_intent
            intent_id = failed_intent.intent_id
            remediation_intent = None
        else:
            intent = None
        try:
            normal_intent = runtime.store.get_intent(intent_id) if failed_intent is None else None
        except (KeyError, NotFound):
            normal_intent = None
        if failed_intent is not None:
            pass
        elif remediation_intent is not None and (normal_intent is None or normal_intent.state == "PENDING"):
            intent = remediation_intent
            intent_id = remediation_intent.intent_id
        else:
            campaign_fp = reg.campaign_fingerprint
            expected_version = 0 if normal_intent is None else normal_intent.version
            try:
                intent = runtime.store.admit_intent(
                    intent_id=intent_id, task_id=reg.task_id, run_id=run_id,
                    campaign_id=runtime.scope.campaign_id,
                    contract_fingerprint=evaluation.contract_fingerprint,
                    campaign_fingerprint=campaign_fp, retry_limit=reg.retry_limit,
                    expected_version=expected_version,
                )
            except Conflict:
                # Another controller changed the intent between read and CAS.
                # Continue unrelated selector candidates and never infer no effect.
                current = runtime.store.get_intent(intent_id)
                results.append(CandidateResult(issue_number, reg.task_id, current.state,
                                               "intent CAS conflicted; no redispatch", intent_id,
                                               current.attempt_id, current.dispatch_id))
                continue
        retry_of = getattr(intent, "retry_of_dispatch_id", None)
        if intent.state in {"CLAIMED", "DISPATCHED", "UNKNOWN", "FAILED"}:
            if not intent.attempt_id:
                results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_READBACK",
                                               "failed or unsettled attempt has no exact attempt identity", intent_id,
                                               intent.attempt_id, intent.dispatch_id))
                continue
            if not intent.dispatch_id:
                if intent.state in {"CLAIMED", "UNKNOWN"}:
                    try:
                        runtime.reconcile_launch(intent_id, reg, intent.attempt_id)
                        intent = runtime.store.get_intent(intent_id)
                    except Exception:
                        pass
                results.append(CandidateResult(issue_number, reg.task_id, intent.state,
                                               "no exact bound dispatch receipt; no retry", intent_id,
                                               intent.attempt_id, intent.dispatch_id))
                continue
            prior_dispatch = intent.dispatch_id
            try:
                settled = ensure_failed_lifecycle(intent)
            except Exception:
                settled = None
            if _exact_settled_failure(settled, run_id=run_id, task_id=reg.task_id,
                                      dispatch_id=prior_dispatch):
                # The authenticated result may have just transitioned CLAIMED
                # to FAILED; reload the exact durable attempt before CAS retry.
                try:
                    intent = runtime.store.get_intent(intent_id)
                except Exception:
                    results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_AUTHORIZATION",
                                                   "failed lifecycle readback was unavailable after journaling",
                                                   intent_id, intent.attempt_id, intent.dispatch_id))
                    continue
                if (intent.state != "FAILED" or not intent.attempt_id
                        or intent.dispatch_id != prior_dispatch
                        or not _failed_result_is_bound(
                            runtime.store.events(intent_id, attempt_id=intent.attempt_id),
                            attempt_id=intent.attempt_id, dispatch_id=prior_dispatch)):
                    results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_AUTHORIZATION",
                                                   "authenticated failed result is not durably bound to this attempt",
                                                   intent_id, intent.attempt_id, intent.dispatch_id))
                    continue
                try:
                    prerequisite_ref = _verified_prerequisite_ref(
                        reg, context, evaluation, runtime.scope, runtime.trusted_verifier_ids)
                except Exception:
                    prerequisite_ref = None
                if prerequisite_ref is None:
                    results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_EVIDENCE",
                                                   "retry requires a current verified prerequisite receipt", intent_id,
                                                   intent.attempt_id, intent.dispatch_id))
                    continue
                try:
                    authorized = runtime.store.authorize_failed_retry(
                        intent_id,
                        expected_version=intent.version,
                        attempt_id=intent.attempt_id,
                        failed_dispatch_id=prior_dispatch,
                        authenticated_settled_failure_ref=settled.authenticated_ref,
                        verified_prerequisite_ref=prerequisite_ref,
                    )
                except Exception:
                    results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_AUTHORIZATION",
                                                   "durable settled-failure retry authorization conflicted or failed", intent_id,
                                                   intent.attempt_id, intent.dispatch_id))
                    continue
                if (getattr(authorized, "intent_id", None) != intent_id
                        or getattr(authorized, "task_id", None) != reg.task_id
                        or getattr(authorized, "contract_fingerprint", None) != reg.contract.fingerprint
                        or getattr(authorized, "retry_of_dispatch_id", None) != prior_dispatch
                        or getattr(authorized, "state", None) != "PENDING"):
                    results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_AUTHORIZATION",
                                                   "store did not return the exact authorized retry intent", intent_id,
                                                   intent.attempt_id, intent.dispatch_id))
                    continue
                intent = authorized
                retry_of = prior_dispatch
            else:
                # Keep existing active/unknown reconciliation behavior, but do
                # not treat absence or ambiguity as authorization for retry.
                if intent.state in {"CLAIMED", "UNKNOWN"}:
                    try:
                        runtime.reconcile_launch(intent_id, reg, intent.attempt_id)
                        intent = runtime.store.get_intent(intent_id)
                    except Exception:
                        pass
                results.append(CandidateResult(issue_number, reg.task_id, intent.state,
                                               "exact settled failure and quiescence were not authenticated; no retry",
                                               intent_id, intent.attempt_id, intent.dispatch_id))
                continue
        if intent.state != "PENDING":
            results.append(CandidateResult(issue_number, reg.task_id, intent.state,
                                           "durable intent is not claimable; reconciliation required", intent_id,
                                           intent.attempt_id, intent.dispatch_id))
            continue
        attempt_id = _identity("attempt", intent_id, str(intent.version))
        try:
            claimed = runtime.store.claim_delivery(intent_id, expected_version=intent.version,
                                                   attempt_id=attempt_id)
        except Conflict:
            # A concurrent pass may have claimed this intent; CAS conflict is
            # not evidence of no start. Read it back and leave it alone.
            current = runtime.store.get_intent(intent_id)
            results.append(CandidateResult(issue_number, reg.task_id, current.state,
                                           "claim CAS conflicted; no redispatch", intent_id,
                                           current.attempt_id, current.dispatch_id))
            continue
        try:
            claimed_retry_of = getattr(claimed, "retry_of_dispatch_id", None)
            if claimed_retry_of != retry_of:
                results.append(CandidateResult(issue_number, reg.task_id, "HELD_RETRY_AUTHORIZATION",
                                               "claimed attempt does not preserve the authorized retry lineage", intent_id,
                                               attempt_id, claimed.dispatch_id))
                continue
            outcome = runtime.launch(reg, attempt_id, retry_of=retry_of)
        except Exception:
            # The start call may have taken effect before its response failed.
            # Preserve CLAIMED and rely on authenticated exact readback later.
            results.append(CandidateResult(issue_number, reg.task_id, "UNKNOWN",
                                           "launch response is unknown; no redispatch", intent_id,
                                           attempt_id))
            continue
        if getattr(outcome, "dispatch_id", None) is None:
            results.append(CandidateResult(issue_number, reg.task_id,
                                           str(getattr(outcome, "outcome", "UNKNOWN")).upper(),
                                           str(getattr(outcome, "reason", "launch was not verified")),
                                           intent_id, attempt_id))
            continue
        try:
            bound = runtime.bind_launch(intent_id, attempt_id, outcome)
        except Exception:
            # A real dispatch exists, but durable binding is uncertain. Stop.
            results.append(CandidateResult(issue_number, reg.task_id, "UNKNOWN",
                                           "launch exists but durable receipt binding is unresolved", intent_id,
                                           attempt_id, getattr(outcome, "dispatch_id", None)))
            continue
        bound_state = "DISPATCHED" if getattr(outcome, "outcome", None) in {"ready", "live_unready"} else "HELD"
        results.append(CandidateResult(issue_number, reg.task_id, bound_state,
                                       "authenticated exact launch receipt is durably bound", intent_id,
                                       attempt_id, getattr(bound, "dispatch_id", None)))
    for issue_number in selector_order:
        if (issue_number not in planned_target_issues
                or any(row.issue_number == issue_number for row in results)):
            continue
        result = materialization_results.get(issue_number)
        if result is None:
            rule = next(rule for rule in remediation_map.values()
                        if rule.target_issue_number == issue_number and rule.approved_plan_id is not None)
            result = CandidateResult(
                issue_number, rule.target_task_id or "", "NOT_NEEDED",
                "approved remediation plan has no currently verified unmet prerequisite")
        results.append(result)
    state = ("PARTIAL" if report_conflicts else
             "READY" if any(row.state == "DISPATCHED" for row in results) else "RECONCILED")
    return PassResult(state,
                      tuple(results), ingested, remediations_created, report_conflicts)


def selector_eligible_issue_numbers(report: Mapping[str, Any]) -> frozenset[int]:
    """Convert only the current selector's READY candidates to issue IDs."""
    if report.get("state") not in {"READY", "EMPTY"}:
        raise ValueError("Project selector did not return a usable READY/EMPTY result")
    rows = report.get("candidates")
    if not isinstance(rows, list):
        raise ValueError("Project selector candidate list is malformed")
    result: set[int] = set()
    for row in rows:
        if not isinstance(row, Mapping) or type(row.get("issue")) is not int:
            raise ValueError("Project selector candidate identity is malformed")
        if row["issue"] in result:
            raise ValueError("Project selector repeated a candidate issue")
        result.add(row["issue"])
    return frozenset(result)


def selector_candidate_order(report: Mapping[str, Any]) -> tuple[int, ...]:
    """Preserve the selector's priority-ranked order for one-pass scheduling."""
    selector_eligible_issue_numbers(report)  # shared strict validation
    return tuple(row["issue"] for row in report["candidates"])


def load_runtime() -> CampaignRuntime:
    """Load the first-party deployment runtime from its approved fixed config."""
    from tools.verification.dependency_admission_runtime import load_runtime as _load_runtime

    runtime = _load_runtime()
    if not isinstance(getattr(runtime, "run_id", None), str) or not runtime.run_id:
        raise RuntimeError("campaign runtime has no exact run_id")
    return runtime


def run_live_selector_pass(*, selector_report: Mapping[str, Any], runtime: CampaignRuntime) -> PassResult:
    """Production seam: live queue output feeds one bounded campaign pass."""
    return reconcile_once(runtime=runtime, run_id=runtime.run_id,
                          eligible_issue_numbers=selector_candidate_order(selector_report))


def run_worker_done_wake_pass(
    *, selector_loader: Callable[[], Mapping[str, Any]], runtime: CampaignRuntime,
    run_id: str, task_id: str, dispatch_id: str, message_id: str,
) -> PassResult:
    """Authenticate one completion callback, then run the normal selector-bound pass once.

    The callback is only a wake signal; it is never passed to evidence evaluation
    or used as launch authority. Runtime verification is read-only and must bind
    the exact mailbox identity to task-scoped worker readback.
    """
    supplied = (run_id, task_id, dispatch_id, message_id)
    if (runtime.run_id != run_id or runtime.scope.run_id != run_id
            or any(not isinstance(value, str) or not value.strip() for value in supplied)):
        raise WorkerDoneWakeError("callback identity is outside the approved campaign scope")
    try:
        wake = runtime.verify_worker_done_wake(run_id, task_id, dispatch_id, message_id)
    except Exception:
        raise WorkerDoneWakeError("authenticated callback readback is unavailable") from None
    if (not isinstance(wake, VerifiedWorkerDoneWake)
            or (wake.run_id, wake.task_id, wake.dispatch_id, wake.message_id)
            != supplied
            or wake.outcome not in {"succeeded", "failed"}
            or not isinstance(wake.authenticated_ref, str) or not wake.authenticated_ref.strip()):
        raise WorkerDoneWakeError("callback identity did not authenticate")
    try:
        registrations = runtime.registrations(run_id)
    except Exception:
        raise WorkerDoneWakeError("approved campaign registrations are unavailable") from None
    is_registered_worker = any(
        isinstance(registration, Registration) and registration.task_id == wake.task_id
        for registration in registrations
    )
    is_approved_verifier = wake.task_id in runtime.trusted_verifier_ids
    if not (is_registered_worker or (is_approved_verifier and wake.outcome == "succeeded")):
        raise WorkerDoneWakeError("callback worker is not registered or an approved verifier")
    if wake.outcome == "failed" and not is_registered_worker:
        raise WorkerDoneWakeError("failed callback is not for a registered campaign worker")
    if not callable(selector_loader):
        raise WorkerDoneWakeError("selector loader is unavailable")
    # Wake identity does not affect the eligible set or evidence. A duplicate
    # callback is safe because all resulting create/launch actions use the
    # normal durable idempotency and exact store claims.
    selector_report = selector_loader()
    return run_live_selector_pass(selector_report=selector_report, runtime=runtime)
