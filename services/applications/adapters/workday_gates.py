"""Pure, fail-closed classification for Workday authentication and answer gates.

This module does not interact with a browser, retain session state, or accept
credentials. Callers must report an explicit user-controlled authentication
completion before a previously blocked session can be classified as resumed.
"""
from __future__ import annotations


def classify_workday_gate(
    *,
    authentication_required: bool = False,
    authentication_was_required: bool = False,
    user_completed_authentication: bool = False,
    answer_known: bool = False,
    sensitive: bool = False,
    question_changed: bool = False,
    question_supported: bool = True,
) -> dict[str, str]:
    """Return a fixed gate status and reason without inferring answers.

    Precedence is authentication, changed/unsupported question, sensitive or
    unknown answer, then explicit user resume. ``user_completed_authentication``
    is a trusted caller attestation, not an instruction to automate a login.
    ``READY_FOR_REVIEW`` permits safe analysis to continue and never authorizes
    form filling or submission. Every flag must be an actual bool; malformed
    state holds for human review.
    """
    flags = (
        authentication_required,
        authentication_was_required,
        user_completed_authentication,
        answer_known,
        sensitive,
        question_changed,
        question_supported,
    )
    if any(type(flag) is not bool for flag in flags):
        return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "INVALID_GATE_STATE"}

    if authentication_required:
        return {"status": "AUTHENTICATION_REQUIRED", "reason": "USER_AUTHENTICATION_REQUIRED"}
    if question_changed:
        return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "QUESTION_CHANGED"}
    if not question_supported:
        return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "QUESTION_UNSUPPORTED"}
    if sensitive:
        return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "SENSITIVE_ANSWER"}
    if not answer_known:
        return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "UNKNOWN_ANSWER"}
    if authentication_was_required:
        if not user_completed_authentication:
            return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "USER_RESUME_UNCONFIRMED"}
        return {"status": "SESSION_RESUMED", "reason": "USER_AUTHENTICATION_COMPLETED"}
    return {"status": "READY_FOR_REVIEW", "reason": "SUPPORTED_KNOWN_ANSWER"}


_CLEARED_STATUSES = frozenset({"READY_FOR_REVIEW", "SESSION_RESUMED"})


def evaluate_workday_gate(observation, signals=None) -> dict:
    """Map existing Workday signals to gate flags, failing closed on anything unclear.

    ``observation`` is a navigation observation as accepted by
    ``workday_navigation.classify_step``. A page that is not a single KNOWN
    step maps to an unsupported question and a stale page to a changed
    question. ``signals`` is an optional mapping of explicit caller
    attestations: ``authentication_required``, ``authentication_was_required``,
    ``user_completed_authentication``, ``answer_known`` and ``sensitive``.
    Present values must be exact bools: any malformed value fails closed as
    ``INVALID_GATE_STATE``. Absent or ``None`` signals keep their conservative
    defaults: absent authentication state means authentication is required, an
    answer is unknown unless ``answer_known is True``, and it is sensitive
    unless ``sensitive is False``. Non-mapping signals are treated as empty.
    ``cleared`` only means no gate blocks further analysis; it never enables
    live interaction or submission.
    """
    from services.applications.adapters.workday_navigation import classify_step

    signals = signals if isinstance(signals, dict) else {}
    attestation_keys = (
        "authentication_required",
        "authentication_was_required",
        "user_completed_authentication",
        "answer_known",
        "sensitive",
    )
    for key in attestation_keys:
        value = signals.get(key)
        if value is not None and type(value) is not bool:
            return {"status": "HUMAN_REVIEW_REQUIRED", "reason": "INVALID_GATE_STATE",
                    "cleared": False}

    def signal(key, default):
        value = signals.get(key)
        return default if value is None else value

    classified = classify_step(observation)
    flags = {
        "authentication_required": signal("authentication_required", True),
        "authentication_was_required": signal("authentication_was_required", False),
        "user_completed_authentication": signal("user_completed_authentication", False),
        "answer_known": signal("answer_known", False),
        "sensitive": signal("sensitive", True),
        "question_changed": classified["stale"] is True,
        "question_supported": classified["status"] == "KNOWN",
    }
    result = classify_workday_gate(**flags)
    return {**result, "cleared": result["status"] in _CLEARED_STATUSES}
