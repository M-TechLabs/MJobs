"""Deterministic prerequisite contracts and bounded graph evaluation.

The evaluator checks bindings in facts/receipts supplied by an authenticated
adapter. It never authenticates receipts or grants the separate authority gate.
The adapter must source trusted verifier identities from transport/configuration,
never from a worker claim.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import json
import re
from typing import Mapping


_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_INVALID_FINGERPRINT = hashlib.sha256(b"invalid-dependency-contract-v1").hexdigest()
MAX_CONTRACT_PINS = 4096
MAX_CONTRACT_EDGES = 16384


class DependencyKind(StrEnum):
    PRODUCER_TASK = "producer_task_completion"
    ARTIFACT = "artifact"
    SCHEMA = "schema"
    SOURCE_COMMIT = "source_commit"
    VALIDATION_EVIDENCE = "validation_evidence"
    INPUT_CONTRACT = "input_contract"


class DependencyState(StrEnum):
    READY = "ready"
    PENDING = "temporarily_pending"
    PERMANENT = "permanent_orphaned"
    INVALID = "invalid"
    CONFLICT = "conflicting"
    CYCLIC = "cyclic"
    UPSTREAM_TERMINAL = "upstream_terminal"
    INTERVENTION = "intervention_required"


class FactState(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TERMINAL = "terminal"
    INTERVENTION = "intervention"


@dataclass(frozen=True, slots=True)
class ScopeIdentity:
    project_id: str
    run_id: str
    campaign_id: str


@dataclass(frozen=True, slots=True)
class DependencyPin:
    """Immutable expected identity/content for one prerequisite."""

    id: str
    kind: DependencyKind
    producer_task_id: str
    content_sha256: str | None = None
    schema_id: str | None = None
    source_ref: str | None = None
    depends_on: tuple[str, ...] = ()
    human_gated: bool = False
    producer_actor_id: str | None = None


@dataclass(frozen=True, slots=True)
class DependencyContract:
    pins: tuple[DependencyPin, ...] = ()
    scope: ScopeIdentity | None = None

    @property
    def fingerprint(self) -> str:
        """Canonical SHA-256, independent of pin/dependency order.

        Malformed contracts get a fixed invalid marker; evaluate_contract
        rejects them before this value can authorize any prerequisite.
        """
        try:
            if not isinstance(self.pins, tuple) or len(self.pins) > MAX_CONTRACT_PINS:
                return _INVALID_FINGERPRINT
            pins = []
            for pin in self.pins:
                if not isinstance(pin, DependencyPin):
                    return _INVALID_FINGERPRINT
                pins.append({
                    "id": pin.id,
                    "kind": pin.kind.value if isinstance(pin.kind, DependencyKind) else pin.kind,
                    "producer_task_id": pin.producer_task_id,
                    "producer_actor_id": pin.producer_actor_id,
                    "content_sha256": pin.content_sha256,
                    "schema_id": pin.schema_id,
                    "source_ref": pin.source_ref,
                    "depends_on": sorted(pin.depends_on) if isinstance(pin.depends_on, tuple) else pin.depends_on,
                    "human_gated": pin.human_gated,
                })
            payload = {"version": 1, "pins": sorted(pins, key=lambda item: str(item["id"]))}
            if self.scope is not None:
                if not isinstance(self.scope, ScopeIdentity):
                    return _INVALID_FINGERPRINT
                payload["scope"] = {
                    "project_id": self.scope.project_id,
                    "run_id": self.scope.run_id,
                    "campaign_id": self.scope.campaign_id,
                }
            encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True,
                                 separators=(",", ":"), allow_nan=False).encode("ascii")
            return hashlib.sha256(encoded).hexdigest()
        except (AttributeError, TypeError, ValueError, UnicodeError):
            return _INVALID_FINGERPRINT


@dataclass(frozen=True, slots=True)
class ProducerFact:
    """Observed task/artifact fact read from the authoritative source."""

    pin_id: str
    kind: DependencyKind
    producer_task_id: str
    state: FactState
    evidence_id: str | None = None
    content_sha256: str | None = None
    schema_id: str | None = None
    source_ref: str | None = None
    producer_actor_id: str | None = None
    scope: ScopeIdentity | None = None


@dataclass(frozen=True, slots=True)
class VerifierResult:
    """Independent verifier receipt, bound to exact contract and evidence."""

    pin_id: str
    verifier_id: str
    contract_fingerprint: str
    producer_task_id: str
    evidence_id: str
    content_sha256: str | None = None
    schema_id: str | None = None
    source_ref: str | None = None
    verified: bool = True
    scope: ScopeIdentity | None = None


@dataclass(frozen=True, slots=True)
class EvaluationContext:
    facts: Mapping[str, ProducerFact] = field(default_factory=dict)
    verifier_results: Mapping[str, VerifierResult] = field(default_factory=dict)
    trusted_verifier_ids: frozenset[str] = frozenset()
    scope: ScopeIdentity | None = None


@dataclass(frozen=True, slots=True)
class PinResult:
    pin_id: str
    state: DependencyState
    reason: str


@dataclass(frozen=True, slots=True)
class Evaluation:
    state: DependencyState
    contract_fingerprint: str
    pins: tuple[PinResult, ...]


def _valid_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeError:
        return False
    return True


def _valid_scope(scope: object) -> bool:
    return isinstance(scope, ScopeIdentity) and all(
        _valid_text(value) for value in (scope.project_id, scope.run_id, scope.campaign_id)
    )


def _pin_invalid(pin: DependencyPin) -> str | None:
    if not _valid_text(pin.id) or not _valid_text(pin.producer_task_id):
        return "pin and producer task IDs must be valid UTF-8 text"
    if not isinstance(pin.kind, DependencyKind):
        return "unknown dependency kind"
    if not _valid_text(pin.producer_actor_id):
        return "producer actor identity is required"
    if type(pin.human_gated) is not bool:
        return "human_gated must be a bool"
    if not isinstance(pin.depends_on, tuple):
        return "dependency IDs must be an immutable tuple"
    if any(not _valid_text(parent) for parent in pin.depends_on):
        return "dependency IDs must be valid UTF-8 text"
    if len(set(pin.depends_on)) != len(pin.depends_on):
        return "duplicate dependency IDs are ambiguous"
    if pin.content_sha256 is not None and (
        not isinstance(pin.content_sha256, str) or not _SHA256.fullmatch(pin.content_sha256)
    ):
        return "content_sha256 must be lowercase SHA-256"
    if pin.kind in (DependencyKind.ARTIFACT, DependencyKind.VALIDATION_EVIDENCE,
                    DependencyKind.SCHEMA, DependencyKind.INPUT_CONTRACT) and not pin.content_sha256:
        return "content hash is required for artifact/schema/evidence/contract pins"
    if pin.schema_id is not None and not _valid_text(pin.schema_id):
        return "schema ID must be valid UTF-8 text"
    if pin.kind == DependencyKind.SCHEMA and not _valid_text(pin.schema_id):
        return "schema ID is required for schema pins"
    if pin.source_ref is not None and not _valid_text(pin.source_ref):
        return "source ref must be valid UTF-8 text"
    if pin.kind == DependencyKind.SOURCE_COMMIT and (
        not isinstance(pin.source_ref, str) or not _COMMIT.fullmatch(pin.source_ref)
    ):
        return "source_ref must be an immutable 40- or 64-character commit ID"
    return None


def _invalid_pin_reason(contract: DependencyContract) -> str | None:
    if not isinstance(contract.pins, tuple):
        return "contract pins must be an immutable tuple"
    if len(contract.pins) > MAX_CONTRACT_PINS:
        return "contract exceeds the bounded pin count"
    if contract.pins and not _valid_scope(contract.scope):
        return "nonempty contract requires exact project/run/campaign scope"
    if contract.scope is not None and not _valid_scope(contract.scope):
        return "contract scope must contain valid project/run/campaign IDs"
    edge_count = 0
    for pin in contract.pins:
        if not isinstance(pin, DependencyPin):
            return "contract contains a malformed pin"
        reason = _pin_invalid(pin)
        if reason:
            return reason
        edge_count += len(pin.depends_on)
        if edge_count > MAX_CONTRACT_EDGES:
            return "contract exceeds the bounded dependency edge count"
    return None


def _cyclic_nodes(nodes: tuple[str, ...], parents: Mapping[str, tuple[str, ...]]) -> set[str]:
    """Find every cyclic strongly connected component without recursion."""
    children: dict[str, list[str]] = {node: [] for node in nodes}
    for node in nodes:
        for parent in parents[node]:
            if parent in children:
                children[parent].append(node)

    visited: set[str] = set()
    finish: list[str] = []
    for start in nodes:
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, index = stack[-1]
            neighbors = parents[node]
            if index < len(neighbors):
                neighbor = neighbors[index]
                stack[-1] = (node, index + 1)
                if neighbor in children and neighbor not in visited:
                    visited.add(neighbor)
                    stack.append((neighbor, 0))
            else:
                finish.append(node)
                stack.pop()

    assigned: set[str] = set()
    cyclic: set[str] = set()
    for start in reversed(finish):
        if start in assigned:
            continue
        component: list[str] = []
        assigned.add(start)
        stack = [start]
        while stack:
            node = stack.pop()
            component.append(node)
            for child in children[node]:
                if child not in assigned:
                    assigned.add(child)
                    stack.append(child)
        if len(component) > 1 or start in parents[start]:
            cyclic.update(component)
    return cyclic


def _invalid_evaluation(contract: DependencyContract, reason: str) -> Evaluation:
    fingerprint = contract.fingerprint if isinstance(contract, DependencyContract) else _INVALID_FINGERPRINT
    ids = [pin.id if isinstance(pin, DependencyPin) and isinstance(pin.id, str) else ""
           for pin in contract.pins[:MAX_CONTRACT_PINS]] if isinstance(contract, DependencyContract) and isinstance(contract.pins, tuple) else [""]
    results = tuple(PinResult(pin_id, DependencyState.INVALID, reason) for pin_id in ids) or (
        PinResult("", DependencyState.INVALID, reason),
    )
    return Evaluation(DependencyState.INVALID, fingerprint, results)


def evaluate_contract(contract: DependencyContract,
                      context: EvaluationContext | None = None) -> Evaluation:
    """Evaluate an exact pinned graph without I/O or authority escalation.

    Missing producer facts are permanent/orphaned. Explicit pending facts are
    temporary. Nonempty contracts, producer facts and verifier receipts must
    all match the same project/run/campaign scope. Empty legacy contracts stay
    ready and do not bypass any separate admission authority gate.
    """
    try:
        if not isinstance(contract, DependencyContract):
            return _invalid_evaluation(DependencyContract(), "contract has an invalid type")
        malformed = _invalid_pin_reason(contract)
        if malformed:
            return _invalid_evaluation(contract, malformed)
        fingerprint = contract.fingerprint
        context = context or EvaluationContext()
        if not isinstance(context, EvaluationContext):
            return _invalid_evaluation(contract, "evaluation context has an invalid type")
        if not contract.pins:
            return Evaluation(DependencyState.READY, fingerprint, ())
        if context.scope != contract.scope:
            return _invalid_evaluation(contract, "evaluation scope differs from contract scope")
        if not isinstance(context.trusted_verifier_ids, frozenset) or any(
            not _valid_text(verifier_id) for verifier_id in context.trusted_verifier_ids
        ):
            return _invalid_evaluation(contract, "trusted verifier identities are malformed")

        pins_by_id: dict[str, DependencyPin] = {}
        duplicate_ids: set[str] = set()
        for pin in contract.pins:
            if pin.id in pins_by_id:
                duplicate_ids.add(pin.id)
            pins_by_id[pin.id] = pin
        parents = {pin_id: tuple(parent for parent in pin.depends_on if parent in pins_by_id)
                   for pin_id, pin in pins_by_id.items()}
        cyclic = _cyclic_nodes(tuple(sorted(pins_by_id)), parents)

        # Kahn order on the acyclic nodes; cycle edges are excluded so all
        # downstream nodes are still evaluated and receive the cycle outcome.
        acyclic = set(pins_by_id) - cyclic
        indegree = {node: sum(parent in acyclic for parent in parents[node]) for node in acyclic}
        children = {node: [] for node in acyclic}
        for node in acyclic:
            for parent in parents[node]:
                if parent in acyclic:
                    children[parent].append(node)
        queue = deque(sorted(node for node, degree in indegree.items() if degree == 0))
        order: list[str] = []
        while queue:
            node = queue.popleft()
            order.append(node)
            for child in sorted(children[node]):
                indegree[child] -= 1
                if indegree[child] == 0:
                    queue.append(child)

        results: dict[str, PinResult] = {
            node: PinResult(node, DependencyState.CYCLIC, "dependency belongs to a cyclic strongly connected component")
            for node in cyclic
        }
        for node in sorted(duplicate_ids):
            results[node] = PinResult(node, DependencyState.CONFLICT, "duplicate pin ID is ambiguous")
        for node in order:
            pin = pins_by_id[node]
            if node in duplicate_ids:
                continue
            if pin.human_gated:
                results[node] = PinResult(node, DependencyState.INTERVENTION,
                                          "prerequisite requires human intervention")
                continue
            missing = [parent for parent in pin.depends_on if parent not in pins_by_id]
            if missing:
                results[node] = PinResult(node, DependencyState.PERMANENT, "referenced prerequisite is orphaned")
                continue
            blocked = [results[parent] for parent in pin.depends_on
                       if parent in results and results[parent].state != DependencyState.READY]
            if blocked:
                states = {item.state for item in blocked}
                precedence = (DependencyState.INVALID, DependencyState.CONFLICT, DependencyState.CYCLIC,
                              DependencyState.PERMANENT, DependencyState.UPSTREAM_TERMINAL,
                              DependencyState.INTERVENTION, DependencyState.PENDING)
                state = next((value for value in precedence if value in states), DependencyState.PENDING)
                results[node] = PinResult(node, state, "upstream prerequisite is not ready")
                continue

            fact = context.facts.get(node)
            receipt = context.verifier_results.get(node)
            if fact is None:
                results[node] = PinResult(node, DependencyState.PERMANENT, "producer fact is missing (orphaned)")
            elif not isinstance(fact, ProducerFact):
                results[node] = PinResult(node, DependencyState.INVALID, "producer fact has an invalid type")
            elif fact.scope != contract.scope:
                results[node] = PinResult(node, DependencyState.CONFLICT, "producer fact scope differs from contract")
            elif not isinstance(fact.kind, DependencyKind):
                results[node] = PinResult(node, DependencyState.INVALID, "producer fact kind must use DependencyKind")
            elif (fact.pin_id != pin.id or fact.kind is not pin.kind
                  or fact.producer_task_id != pin.producer_task_id
                  or fact.producer_actor_id != pin.producer_actor_id):
                results[node] = PinResult(node, DependencyState.CONFLICT, "producer identity differs from immutable pin")
            elif not isinstance(fact.state, FactState):
                results[node] = PinResult(node, DependencyState.INVALID, "producer state is malformed")
            elif fact.state == FactState.PENDING:
                results[node] = PinResult(node, DependencyState.PENDING, "producer is temporarily pending")
            elif fact.state in (FactState.FAILED, FactState.TERMINAL):
                results[node] = PinResult(node, DependencyState.UPSTREAM_TERMINAL, "producer ended without success")
            elif fact.state == FactState.INTERVENTION:
                results[node] = PinResult(node, DependencyState.INTERVENTION, "producer requires human intervention")
            elif fact.state != FactState.SUCCEEDED:
                results[node] = PinResult(node, DependencyState.INVALID, "unknown producer fact state")
            elif not isinstance(receipt, VerifierResult):
                results[node] = PinResult(node, DependencyState.INVALID, "independent verifier receipt is missing or malformed")
            elif type(receipt.verified) is not bool or receipt.verified is not True:
                results[node] = PinResult(node, DependencyState.INVALID, "verifier result must be exactly true")
            elif (not _valid_text(receipt.verifier_id)
                  or receipt.verifier_id not in context.trusted_verifier_ids):
                results[node] = PinResult(node, DependencyState.INVALID, "verifier identity is not trusted by the adapter")
            elif receipt.scope != contract.scope:
                results[node] = PinResult(node, DependencyState.CONFLICT, "verifier receipt scope differs from contract")
            elif receipt.verifier_id == pin.producer_actor_id:
                results[node] = PinResult(node, DependencyState.INVALID, "producer cannot verify its own prerequisite")
            elif receipt.verifier_id == pin.producer_task_id:
                results[node] = PinResult(node, DependencyState.INVALID, "producer task cannot verify its own prerequisite")
            elif (receipt.contract_fingerprint != fingerprint
                  or receipt.pin_id != pin.id
                  or receipt.producer_task_id != pin.producer_task_id
                  or not _valid_text(receipt.evidence_id)
                  or fact.evidence_id != receipt.evidence_id):
                results[node] = PinResult(node, DependencyState.CONFLICT, "verifier receipt is stale or bound to different evidence")
            elif (fact.content_sha256 != receipt.content_sha256
                  or fact.schema_id != receipt.schema_id
                  or fact.source_ref != receipt.source_ref
                  or (pin.content_sha256 is not None and pin.content_sha256 != receipt.content_sha256)
                  or (pin.schema_id is not None and pin.schema_id != receipt.schema_id)
                  or (pin.source_ref is not None and pin.source_ref != receipt.source_ref)):
                results[node] = PinResult(node, DependencyState.CONFLICT, "evidence content/schema/source differs from immutable pin")
            else:
                results[node] = PinResult(node, DependencyState.READY, "producer and independent evidence match exact scope and pins")

        ordered = tuple(results[node] for node in sorted(results))
        states = {item.state for item in ordered}
        precedence = (DependencyState.INVALID, DependencyState.CONFLICT, DependencyState.CYCLIC,
                      DependencyState.PERMANENT, DependencyState.UPSTREAM_TERMINAL,
                      DependencyState.INTERVENTION, DependencyState.PENDING)
        overall = next((value for value in precedence if value in states), DependencyState.READY)
        return Evaluation(overall, fingerprint, ordered)
    except Exception:
        # Public input is untrusted. Malformed runtime shapes fail closed and
        # must never leak TypeError/UnicodeError/recursion failures to callers.
        return _invalid_evaluation(contract if isinstance(contract, DependencyContract) else DependencyContract(),
                                   "malformed dependency or evidence input")
