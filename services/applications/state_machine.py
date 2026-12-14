"""Explicit MJ-REQ-137 application state machine.

The canonical durable names are the values enforced by the applications table
CHECK constraint in ``packages.persistence.models``. The issue's example list
is illustrative; ``ISSUE_STATE_EQUIVALENCE`` records, for every example name,
whether it is the same durable state, a trace substep, or a different record
(job discovery, tracking, document generation) so the two vocabularies are
never silently conflated.

``APPLICATION_TRANSITIONS`` is the authoritative edge set. It is closed over
the persisted states, every target is itself a persisted state, and terminal
states have no outgoing edges. ``Store.transition`` consults it after the
existing receipt/precondition guards, so a caller cannot reopen a terminal
effect, skip an execution phase, or move backwards through the lifecycle just
by supplying the current expected state.
"""
from __future__ import annotations

from packages.persistence.models import APPLICATION_STATES

# Application states whose effect must never be rewritten. Exact same-state
# replay of CONFIRMED remains a no-op at the Store layer, not a transition.
TERMINAL_STATES = frozenset({
    "CONFIRMED",
    "EXTERNALLY_APPLIED",
    "FAILED",
    "CANCELLED",
    "REJECTED",
    "DISCARDED",
})

# A verified receipt may only promote a row that already entered submission.
CONFIRMABLE_SOURCES = frozenset({"SUBMITTING", "SUBMISSION_UNCONFIRMED"})

# Explicit adjacency. Same-state entries extend the durable trace with a new
# step (for example FILLING -> FILLING with DETECT_FORM) but are not terminal
# reopens. Terminal states are intentionally empty.
APPLICATION_TRANSITIONS = {
    "DRAFT": frozenset({
        "DRAFT", "PREPARED", "CANCELLED", "DISCARDED", "REJECTED", "UNKNOWN",
    }),
    "QUEUED": frozenset({
        "QUEUED", "STARTED", "FILLING", "PREPARED", "CANCELLED", "FAILED",
        "BLOCKED", "DEAD_LETTERED", "REVIEW_REQUIRED",
    }),
    "STARTED": frozenset({
        "STARTED", "FILLING", "PREPARED", "CANCELLED", "FAILED", "BLOCKED",
        "REVIEW_REQUIRED",
    }),
    "PREPARED": frozenset({
        "PREPARED", "FILLING", "QUEUED", "READY_TO_SUBMIT", "DRY_RUN_COMPLETE",
        # No pre-submit shortcut into SUBMITTING/SUBMISSION_UNCONFIRMED: the
        # only admission edge is READY_TO_SUBMIT -> SUBMITTING.
        "REVIEW_REQUIRED", "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED",
        "CANCELLED", "DISCARDED", "FAILED", "REJECTED", "BLOCKED",
    }),
    "FILLING": frozenset({
        "FILLING", "PREPARED", "READY_TO_SUBMIT", "DRY_RUN_COMPLETE",
        "REVIEW_REQUIRED", "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED",
        "CANCELLED", "FAILED", "BLOCKED",
    }),
    "AUTH_REQUIRED": frozenset({
        "AUTH_REQUIRED", "FILLING", "PREPARED", "REVIEW_REQUIRED",
        "USER_INTERVENTION_REQUIRED", "CANCELLED", "FAILED", "DISCARDED",
    }),
    "USER_INTERVENTION_REQUIRED": frozenset({
        "USER_INTERVENTION_REQUIRED", "FILLING", "PREPARED", "REVIEW_REQUIRED",
        "AUTH_REQUIRED", "CANCELLED", "FAILED", "DISCARDED",
    }),
    "READY_TO_SUBMIT": frozenset({
        "READY_TO_SUBMIT", "DRY_RUN_COMPLETE", "SUBMITTING",
        "REVIEW_REQUIRED", "PREPARED", "CANCELLED", "FAILED", "BLOCKED",
    }),
    "DRY_RUN_COMPLETE": frozenset({
        "DRY_RUN_COMPLETE", "FILLING", "PREPARED", "READY_TO_SUBMIT",
        "REVIEW_REQUIRED", "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED",
        "CANCELLED", "FAILED", "DISCARDED",
    }),
    "REVIEW_REQUIRED": frozenset({
        "REVIEW_REQUIRED", "FILLING", "PREPARED", "READY_TO_SUBMIT",
        "DRY_RUN_COMPLETE", "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED",
        "CANCELLED", "FAILED", "REJECTED", "DISCARDED",
    }),
    "SUBMITTING": frozenset({
        "SUBMITTING", "CONFIRMED", "SUBMISSION_UNCONFIRMED",
        "REVIEW_REQUIRED", "FAILED", "BLOCKED",
    }),
    "SUBMISSION_UNCONFIRMED": frozenset({"CONFIRMED"}),
    "CONFIRMED": frozenset(),
    "EXTERNALLY_APPLIED": frozenset(),
    "FAILED": frozenset(),
    "CANCELLED": frozenset(),
    "REJECTED": frozenset(),
    "DISCARDED": frozenset(),
    "BLOCKED": frozenset({
        "BLOCKED", "REVIEW_REQUIRED", "FAILED", "CANCELLED", "DEAD_LETTERED",
    }),
    "DEAD_LETTERED": frozenset({"DEAD_LETTERED", "REVIEW_REQUIRED"}),
    "UNKNOWN": frozenset({
        "UNKNOWN", "REVIEW_REQUIRED", "PREPARED", "CANCELLED", "DISCARDED",
    }),
}

# The issue #138 example vocabulary and how this codebase represents it.
# EQUIVALENT: the canonical durable state; SUBSTEP: a trace phase within a
# canonical state; OUTSIDE: a different record type or a tracking concept.
ISSUE_STATE_EQUIVALENCE = {
    "DISCOVERED": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "Job discovery; no application row exists yet.",
    },
    "SHORTLISTED": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "User job shortlist, not a durable application execution state.",
    },
    "DOCUMENTS_PENDING": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "Document-generation operation state; the application row is DRAFT/PREPARED.",
    },
    "DOCUMENTS_READY": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "Derived from persisted document versions, not an application state.",
    },
    "READY_TO_APPLY": {
        "kind": "EQUIVALENT", "canonical": "READY_TO_SUBMIT",
        "note": "Same reviewed-and-validated precondition under the durable name.",
    },
    "QUEUED": {
        "kind": "EQUIVALENT", "canonical": "QUEUED",
        "note": "Application row is queued for an admitted execution.",
    },
    "STARTING": {
        "kind": "EQUIVALENT", "canonical": "STARTED",
        "note": "Execution has started but no page phase is recorded yet.",
    },
    "NAVIGATING": {
        "kind": "SUBSTEP", "canonical": None,
        "note": "FILLING with trace phase NAVIGATE.",
    },
    "FILLING": {
        "kind": "EQUIVALENT", "canonical": "FILLING",
        "note": "Pages and form controls are being filled.",
    },
    "WAITING_FOR_REVIEW": {
        "kind": "EQUIVALENT", "canonical": "REVIEW_REQUIRED",
        "note": "Durable review stop before submission.",
    },
    "USER_INTERVENTION_REQUIRED": {
        "kind": "EQUIVALENT", "canonical": "USER_INTERVENTION_REQUIRED",
        "note": "Challenge or manual step blocks progress.",
    },
    "VALIDATING": {
        "kind": "SUBSTEP", "canonical": None,
        "note": "FILLING -> READY_TO_SUBMIT with trace phase VALIDATE.",
    },
    "SUBMITTING": {
        "kind": "EQUIVALENT", "canonical": "SUBMITTING",
        "note": "Submission has been admitted and a receipt is pending.",
    },
    "SUBMISSION_UNCONFIRMED": {
        "kind": "EQUIVALENT", "canonical": "SUBMISSION_UNCONFIRMED",
        "note": "Submission outcome is unknown; only receipt reconciliation may confirm it.",
    },
    "SUBMITTED": {
        "kind": "EQUIVALENT", "canonical": "SUBMITTING",
        "note": "No receipt-free confirmed state exists; SUBMITTING/SUBMISSION_UNCONFIRMED remain unconfirmed until CONFIRMED.",
    },
    "CONFIRMED": {
        "kind": "EQUIVALENT", "canonical": "CONFIRMED",
        "note": "Verified receipt-backed confirmation; terminal.",
    },
    "FAILED": {
        "kind": "EQUIVALENT", "canonical": "FAILED",
        "note": "Execution failed; terminal for the application row. Retry is a new attempt.",
    },
    "RETRY_PENDING": {
        "kind": "SUBSTEP", "canonical": None,
        "note": "A new APPLY_MOCK operation/attempt while the application stays editable.",
    },
    "REJECTED": {
        "kind": "EQUIVALENT", "canonical": "REJECTED",
        "note": "Application rejected; terminal.",
    },
    "INTERVIEW": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "Job tracking stage, not an application execution state.",
    },
    "OFFER": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "Job tracking stage, not an application execution state.",
    },
    "WITHDRAWN": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "User tracking stage; execution cancellation uses CANCELLED.",
    },
    "ARCHIVED": {
        "kind": "OUTSIDE", "canonical": None,
        "note": "List visibility, not an execution state.",
    },
}

assert set(APPLICATION_TRANSITIONS) == set(APPLICATION_STATES), (
    "APPLICATION_TRANSITIONS must be closed over APPLICATION_STATES"
)
assert all(
    target in APPLICATION_STATES
    for targets in APPLICATION_TRANSITIONS.values()
    for target in targets
), "every transition target must be a persisted application state"
assert all(
    APPLICATION_TRANSITIONS[state] == frozenset() for state in TERMINAL_STATES
), "terminal application states must have no outgoing edges"
assert CONFIRMABLE_SOURCES <= set(APPLICATION_STATES)


def is_transition_allowed(current: str, target: str) -> bool:
    """Return whether ``current -> target`` is in the explicit edge set."""
    return target in APPLICATION_TRANSITIONS.get(current, frozenset())


def assert_transition_allowed(current: str, target: str) -> None:
    """Fail closed for an edge outside the explicit contract."""
    if not is_transition_allowed(current, target):
        raise ValueError(
            f"Unsafe application transition from {current} to {target}"
        )
