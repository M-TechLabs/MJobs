"""Value-free reuse decisions shared by answer suggestions and preflight.

A match is advisory evidence only. It does not approve an answer for export,
autofill, or submission. Existing application-specific review remains required.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re

from services.documents.answers import (
    DEFAULT_ANSWER_CONFIDENCE_POLICY,
    validate_answer_confidence_policy,
)
from services.answers.question_sensitivity import classify_question, is_sensitive_question


_BINDING_FIELDS = ("id", "question", "text", "source", "confidence", "verified",
                   "user_approved", "requires_review", "allowed_for_auto_use")


def is_review_sensitive_question(question):
    """Recognize known private, demographic and legal wording without inference."""
    return is_sensitive_question(question)


def _snapshot_value(value):
    # Only profile scalar fields participate. Unexpected values cannot introduce
    # executable serialization or leak arbitrary profile objects into a result.
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return {"invalid_type": type(value).__name__}


def assess_answer_review(question, profile_answers, policy=None, *, expected_fingerprint=None,
                         reviewed_ordinary_questions=()):
    """Assess one question against a bounded immutable saved-answer snapshot.

    ``matches`` contains IDs and matching evidence, never answer values. A
    conflicting, unknown, sensitive, or changed snapshot returns no reusable IDs.
    Consumers can bind a pending review to ``fingerprint`` and re-evaluate on
    resume; an old fingerprint cannot establish approval of new answer bytes.
    """
    policy = validate_answer_confidence_policy(
        dict(DEFAULT_ANSWER_CONFIDENCE_POLICY) if policy is None else policy,
    )
    valid_question = isinstance(question, str) and bool(question.strip()) and len(question) <= 2000
    valid_rows = isinstance(profile_answers, (list, tuple)) and len(profile_answers) <= 1000
    rows = [row for row in profile_answers if isinstance(row, dict)] if valid_rows else []
    bindings = [{field: _snapshot_value(row.get(field)) for field in _BINDING_FIELDS} for row in rows]
    # Canonical row order makes database readback ordering immaterial.
    encoded_rows = sorted(json.dumps(row, sort_keys=True, ensure_ascii=True) for row in bindings)
    encoded = json.dumps({"schema": 3, "question": question if valid_question else None,
                          "answers": encoded_rows, "policy": policy,
                          "valid_rows": valid_rows}, sort_keys=True, ensure_ascii=True)
    fingerprint = hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def decision(reason, matches=None):
        return {"review_required": reason is not None, "reason": reason,
                "fingerprint": fingerprint, "matches": matches or []}

    if expected_fingerprint is not None and (
            not isinstance(expected_fingerprint, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_fingerprint)
            or not hmac.compare_digest(expected_fingerprint, fingerprint)):
        return decision("CHANGED_ANSWER")
    if not valid_question or not valid_rows:
        return decision("UNKNOWN_ANSWER")
    question_class = classify_question(question)
    if question_class == "SENSITIVE":
        return decision("SENSITIVE_QUESTION")
    # Retain conflict warnings without projecting any saved candidate.
    key = question.strip(" .?!,:;*").lower()
    values = {row["text"].strip() for row in rows
              if isinstance(row.get("question"), str) and isinstance(row.get("text"), str)
              and row["question"].strip(" .?!,:;*").lower() == key
              and row.get("verified") is True and row.get("user_approved") is True
              and type(row.get("confidence")) in (int, float)
              and policy["minimum_saved_answer_confidence"] <= row["confidence"] <= 100}
    return decision("CONFLICTING_ANSWERS" if len(values) > 1 else "UNKNOWN_QUESTION")
