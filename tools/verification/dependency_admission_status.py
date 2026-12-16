"""Read-only, time-bounded admission status projection (MJ item 59, #1640).

This module reads only the public durable store API (``get_intent`` and ``events``)
for intents identified exactly as the admission controller identifies them, plus the
immutable scoped registrations and remediation rules supplied by the caller. It never
opens Orca, the network, worker output, or private artifacts, and never writes. The
store's private SQL is not used here.

Output is a fixed-shape projection. Proof references, dispatch IDs, receipt references,
evidence values, worker summaries, contract hashes and source references are excluded.
Every string that reaches the output passes a strict identifier or text whitelist;
anything else is replaced by ``"[redacted]"`` and counted. Detail that no durable
record supports is labelled ``"unavailable"`` rather than inferred.

The projection is deterministic for a fixed store state, clock and input order, so a
restarted process that reopens the same store file yields the same projection.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import re
import sqlite3
import time
from typing import Any

from tools.verification.dependency_admission import ScopeIdentity
from tools.verification.dependency_admission_store import NotFound, StoreError
from tools.verification.orca_blocker_report import CLASSES as BLOCKER_CLASSES
from tools.verification.orca_blocker_report import RECOMMENDED_ACTIONS as _ACTIONS
from tools.verification.dependency_admission_controller import (
    Registration,
    RemediationRule,
    _identity,
)

SCHEMA = "mjobs.admission_status"
VERSION = 1
DEFAULT_DEADLINE_SECONDS = 2.0
MAX_TASKS = 500
MAX_EVENTS_PER_INTENT = 20
MAX_TEXT = 200
REDACTED = "[redacted]"

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_MESSAGE_ID = re.compile(r"^msg_[A-Za-z0-9]{8,32}$")
_SAFE_EVENT_TYPE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_PRINTABLE = re.compile(r"^[\x20-\x7e]*$")

_RECOVERY = {
    "PENDING": "claimable_on_next_pass",
    "CLAIMED": "reconcile_required_no_redispatch",
    "UNKNOWN": "reconcile_required_no_redispatch",
    "DISPATCHED": "in_flight",
    "SUCCEEDED": "complete",
    "INTERVENTION": "operator_intervention_required",
}
_RECOVERY_REASON = {
    "claimable_on_next_pass": "durable intent is PENDING; a later pass may claim it",
    "reconcile_required_no_redispatch": "an attempt may have taken effect; exact readback is required before any new claim",
    "in_flight": "an authenticated dispatch is bound to the attempt",
    "complete": "the durable intent is SUCCEEDED",
    "operator_intervention_required": "the store recorded an intervention; see intervention text",
}


class _Deadline(Exception):
    """Internal: the projection budget was exhausted before a read could start."""


class _Redactions:
    def __init__(self) -> None:
        self.count = 0

    def ident(self, value: object) -> str:
        if isinstance(value, str) and _SAFE_ID.fullmatch(value):
            return value
        self.count += 1
        return REDACTED

    def text(self, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            self.count += 1
            return REDACTED
        if len(value) <= MAX_TEXT and _PRINTABLE.fullmatch(value):
            return value
        self.count += 1
        return REDACTED


def _budget(deadline: float, clock: Callable[[], float]) -> None:
    if clock() >= deadline:
        raise _Deadline()


def _intent_view(intent: Any, red: _Redactions, now: float) -> dict[str, Any]:
    state = red.ident(intent.state) if isinstance(intent.state, str) else REDACTED
    recovery = _RECOVERY.get(intent.state, "unknown_state") if isinstance(intent.state, str) else "unknown_state"
    next_at = intent.next_attempt_at
    if recovery == "claimable_on_next_pass" and next_at is not None and next_at > now:
        recovery = "retry_scheduled"
    return {
        "state": state,
        "version": intent.version,
        "recovery": {"state": recovery, "reason": _RECOVERY_REASON.get(recovery, "state not recognised; manual review")},
        "attempt_present": intent.attempt_id is not None,
        "retry": {
            "retry_count": intent.retry_count,
            "retry_limit": intent.retry_limit,
            "next_attempt_at": next_at,
            "last_retry_at": "unavailable: the store does not record the time of the last retry",
        },
        "intervention": red.text(intent.intervention),
    }


def _pin_view(pin: Any, red: _Redactions) -> dict[str, Any]:
    kind = getattr(pin.kind, "value", pin.kind)
    return {
        "pin_id": red.ident(pin.id),
        "kind": red.ident(kind),
        "producer_task_id": red.ident(pin.producer_task_id),
        "depends_on": [red.ident(item) for item in pin.depends_on],
    }


def _blocker_views(events: Sequence[Mapping[str, Any]], pin_ids: frozenset[str],
                   red: _Redactions) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    blockers: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for event in events[:MAX_EVENTS_PER_INTENT]:
        event_type = event.get("event_type")
        if isinstance(event_type, str) and _SAFE_EVENT_TYPE.fullmatch(event_type):
            safe_type = event_type
        else:
            red.count += 1
            safe_type = REDACTED
        history.append({
            "event_type": safe_type,
            "attempt_present": isinstance(event.get("attempt_id"), str),
            "created_at": event.get("created_at") if isinstance(event.get("created_at"), (int, float)) else None,
        })
        payload = event.get("payload")
        if event_type != "ORCA_BLOCKER_REPORT" or not isinstance(payload, Mapping):
            continue
        cls = payload.get("class")
        missing = payload.get("missing_dependencies")
        if cls is not None and cls not in BLOCKER_CLASSES:
            cls = REDACTED
            red.count += 1
        deps = []
        if isinstance(missing, list):
            for dep in missing:
                if isinstance(dep, str) and dep in pin_ids:
                    deps.append(dep)
                else:
                    # Not a pin of this immutable contract: never displayed as a prerequisite.
                    deps.append("[not-in-contract]")
                    red.count += 1
        else:
            deps = [REDACTED]
            red.count += 1
        message_id = payload.get("message_id")
        if message_id is None:
            safe_message = None
        elif isinstance(message_id, str) and _SAFE_MESSAGE_ID.fullmatch(message_id):
            safe_message = message_id
        else:
            safe_message = REDACTED
            red.count += 1
        refs = payload.get("evidence_refs")
        action = payload.get("recommended_action")
        if action is None or action in _ACTIONS:
            safe_action = action
        else:
            safe_action = REDACTED
            red.count += 1
        blockers.append({
            "class": cls,
            "missing_dependencies": deps,
            "message_id": safe_message,
            "sequence": payload.get("sequence") if type(payload.get("sequence")) is int else None,
            # Evidence values and worker summaries are private to the report and are not projected.
            "evidence_ref_count": len(refs) if isinstance(refs, list) else None,
            "recommended_action": safe_action,
        })
    return blockers, history


def _task_view(reg: Registration, *, run_id: str, scope: ScopeIdentity, rules_by_target: Mapping[str, list[RemediationRule]],
               rules_by_key: Mapping[tuple[str, str], RemediationRule], store: Any, now: float,
               deadline: float, clock: Callable[[], float], red: _Redactions) -> dict[str, Any]:
    contract_fp = reg.contract.fingerprint
    pin_ids = frozenset(pin.id for pin in reg.contract.pins)
    view: dict[str, Any] = {
        "issue": reg.issue_number,
        "task_id": red.ident(reg.task_id),
        "contract_fingerprint_prefix": contract_fp[:16] if re.fullmatch(r"[0-9a-f]{64}", contract_fp) else REDACTED,
        "scope": {"run_id": red.ident(scope.run_id), "campaign_id": red.ident(scope.campaign_id)},
        "prerequisites": [_pin_view(pin, red) for pin in reg.contract.pins],
        "intent": None,
        "intent_availability": "unavailable: not read",
        "blockers": [],
        "history": [],
        "remediations": [],
        "unavailable": [],
    }
    intent_id = _identity("intent", run_id, reg.task_id, scope.campaign_id, contract_fp)
    view["intent_id_prefix"] = intent_id[:16]
    try:
        _budget(deadline, clock)
        intent = store.get_intent(intent_id)
    except _Deadline:
        view["intent_availability"] = "unavailable: projection time budget exhausted"
        view["unavailable"].append("source intent")
        return view
    except NotFound:
        view["intent_availability"] = "absent: no durable intent record for this registration"
    except (StoreError, sqlite3.Error, OSError, ValueError):
        view["intent_availability"] = "unavailable: durable store read failed"
        view["unavailable"].append("source intent")
    else:
        view["intent"] = _intent_view(intent, red, now)
        view["intent_availability"] = "present"
        try:
            _budget(deadline, clock)
            events = store.events(intent_id)
        except _Deadline:
            view["unavailable"].append("history: time budget exhausted")
        except (StoreError, sqlite3.Error, OSError, ValueError):
            view["unavailable"].append("history: durable store read failed")
        else:
            events = [e for e in events if isinstance(e, Mapping)]
            view["blockers"], view["history"] = _blocker_views(events, pin_ids, red)

    for rule in rules_by_target.get(reg.task_id, []):
        rem_id = _identity("remediation", scope.campaign_id, rule.dependency_id, reg.task_id, contract_fp)
        entry: dict[str, Any] = {
            "dependency_id": red.ident(rule.dependency_id),
            "blocker_class": red.ident(rule.blocker_class),
            "intent_id_prefix": rem_id[:16],
            "retry_limit": rule.retry_limit,
        }
        try:
            _budget(deadline, clock)
            rem = store.get_intent(rem_id)
        except _Deadline:
            entry["intent_availability"] = "unavailable: projection time budget exhausted"
        except NotFound:
            entry["intent_availability"] = "absent: remediation not yet created"
        except (StoreError, sqlite3.Error, OSError, ValueError):
            entry["intent_availability"] = "unavailable: durable store read failed"
        else:
            entry["intent_availability"] = "present"
            entry["intent"] = _intent_view(rem, red, now)
        view["remediations"].append(entry)

    # Dependency relationships: mapped remediation targets for each blocker's missing pins.
    for blocker in view["blockers"]:
        mapped = []
        for dep in blocker["missing_dependencies"]:
            rule = rules_by_key.get((blocker["class"], dep))
            mapped.append({
                "dependency_id": dep,
                "remediation_target_issue": rule.target_issue_number if rule is not None else None,
            })
        blocker["mapped_remediations"] = mapped
    return view


def admission_status(
    *,
    store: Any,
    run_id: str,
    scope: ScopeIdentity,
    registrations: Sequence[Registration],
    remediation_rules: Sequence[RemediationRule] = (),
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Project durable admission status for one campaign run. Never writes.

    ``store`` needs only ``get_intent(intent_id)`` and ``events(intent_id)``. Callers
    must open an existing store without creating it; see the module docstring.
    """
    red = _Redactions()
    deadline = clock() + float(deadline_seconds)
    now = wall_clock()
    issues: list[str] = []
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id must be a non-empty string")
    if not isinstance(scope, ScopeIdentity) or scope.run_id != run_id:
        raise ValueError("scope must be a ScopeIdentity for this run")

    regs = [reg for reg in registrations if isinstance(reg, Registration)]
    if len(regs) != len(registrations):
        issues.append("malformed registrations were skipped")
    regs = sorted(regs, key=lambda item: (item.issue_number, item.task_id))[:MAX_TASKS]
    if len(registrations) > MAX_TASKS:
        issues.append("registrations truncated at the projection bound")

    rules = [rule for rule in remediation_rules if isinstance(rule, RemediationRule)]
    rules_by_target: dict[str, list[RemediationRule]] = {}
    rules_by_key: dict[tuple[str, str], RemediationRule] = {}
    for rule in sorted(rules, key=lambda r: (r.blocker_class, r.dependency_id, r.target_task_id)):
        rules_by_target.setdefault(rule.target_task_id, []).append(rule)
        rules_by_key.setdefault((rule.blocker_class, rule.dependency_id), rule)

    tasks: list[dict[str, Any]] = []
    budget_exhausted = False
    for reg in regs:
        if clock() >= deadline:
            budget_exhausted = True
            issues.append("projection time budget exhausted; remaining tasks not read")
            break
        tasks.append(_task_view(reg, run_id=run_id, scope=scope, rules_by_target=rules_by_target,
                                rules_by_key=rules_by_key, store=store, now=now, deadline=deadline,
                                clock=clock, red=red))
    complete = not budget_exhausted and not issues and all(
        t["intent_availability"] == "present" or t["intent_availability"].startswith("absent")
        for t in tasks
    )
    return {
        "schema": SCHEMA,
        "version": VERSION,
        "read_only": True,
        "run_id": red.ident(run_id),
        "scope": {"project_id": red.ident(scope.project_id), "campaign_id": red.ident(scope.campaign_id)},
        "complete": complete,
        "issues": issues,
        "task_count": len(tasks),
        "tasks": tasks,
        "redactions": red.count,
    }


def render_admission_status(status: Mapping[str, Any]) -> str:
    """Deterministic ASCII JSON; control characters and non-ASCII are escaped by the encoder."""
    if not isinstance(status, Mapping) or status.get("schema") != SCHEMA:
        raise ValueError("not an admission status projection")
    return json.dumps(status, ensure_ascii=True, sort_keys=True, indent=2, allow_nan=False)
