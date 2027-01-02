"""Recorded per-question approval metadata (MJ-REQ-105).

Decision: always ask for review; no automatic reuse. A recorded approval is
retained as profile data and may label a suggestion, but it never authorizes
automatic use, export, resume, preflight mapping, mock binding or generation.
Every saved-bank or generated answer must be reviewed for the specific
application regardless of any recorded approval.

An approval still stops applying when the text differs, or when a fact it
cites is edited, unapproved, or removed.
"""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import delete, select

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert

MAX_QUESTION_LENGTH = 2000
MAX_TEXT_LENGTH = 10000
MAX_APPROVED_FACTS = 20
MAX_APPROVALS = 1000

# Differences that do not change what a question asks. Symbols such as + and #,
# and letters outside ASCII, are deliberately absent: they can carry meaning.
# The browser matcher folds the same set.
_SENTENCE_PUNCTUATION = re.compile(
    r"[\s.,;:?!'\"’‘“”()\[\]{}\-–—_*/…¿¡？！。，：；]+")


def question_key(question):
    """Normalize case, spacing and sentence punctuation only."""
    if not isinstance(question, str):
        return ""
    return _SENTENCE_PUNCTUATION.sub(" ", question.lower()).strip()


def is_answer_approved(approvals, question, text, fact_ids=None):
    """Return whether this exact text is approved for this question.

    ``fact_ids`` is supplied for generated answers, whose approval must cite the
    same facts. Missing or malformed input is never approved.
    """
    key = question_key(question)
    if not key or not isinstance(text, str) or not text.strip():
        return False
    from services.answers.review import is_review_sensitive_question
    if is_review_sensitive_question(question):
        return False
    if not isinstance(approvals, (list, tuple)):
        return False
    for approval in approvals:
        if not isinstance(approval, dict) or approval.get("question_key") != key:
            continue
        if approval.get("text") != text.strip():
            continue
        if fact_ids is not None and approval.get("fact_ids") != list(fact_ids):
            continue
        return True
    return False


def _facts_digest(fact_ids, profile_facts):
    """Bind cited fact content; None when any cited fact is no longer approved."""
    cited = []
    for fact_id in fact_ids:
        rows = [row for row in profile_facts or []
                if isinstance(row, dict) and row.get("fact_id", row.get("id")) == fact_id]
        if len(rows) != 1:
            return None
        row = rows[0]
        if row.get("verified") is not True or row.get("user_approved") is not True:
            return None
        cited.append([fact_id, row.get("text"), row.get("source")])
    encoded = json.dumps(cited, ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _rows(connection, profile_id):
    table = m.answer_approvals
    return connection.execute(select(table).where(table.c.profile_id == profile_id)
                              .order_by(table.c.question_key)
                              .limit(MAX_APPROVALS)).mappings().all()


def active_answer_approvals(store, profile, *, connection=None):
    """Return approvals that still apply to this profile snapshot."""
    if connection is None:
        with store.engine.connect() as owned:
            return active_answer_approvals(store, profile, connection=owned)
    active = []
    for row in _rows(connection, profile["id"]):
        fact_ids = row["fact_ids"] or []
        if _facts_digest(fact_ids, profile.get("facts", [])) != row["facts_sha256"]:
            continue
        active.append({"id": row["id"], "question": row["question"],
                       "question_key": row["question_key"], "text": row["answer_text"],
                       "fact_ids": list(fact_ids), "approved_at": row["approved_at"]})
    return active


def approve_answer(store, profile_id, question, text, fact_ids=None):
    """Record a deliberate approval, replacing any earlier one for this question."""
    from services.answers.review import is_review_sensitive_question
    from services.documents.answer_confidence import generated_factual_confidence

    fact_ids = [] if fact_ids is None else fact_ids
    if (not question_key(question) or len(question) > MAX_QUESTION_LENGTH
            or not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_LENGTH
            or not isinstance(fact_ids, list) or len(fact_ids) > MAX_APPROVED_FACTS
            or any(not isinstance(value, str) or not value.strip() or len(value) > 128
                   for value in fact_ids)
            or len(set(fact_ids)) != len(fact_ids)):
        raise ValueError("ANSWER_APPROVAL_INVALID")
    if is_review_sensitive_question(question):
        raise ValueError("ANSWER_APPROVAL_SENSITIVE_QUESTION")
    question, text = question.strip(), text.strip()
    key = question_key(question)
    with store.engine.begin() as connection:
        profile = store.profile(profile_id, connection=connection)
        if fact_ids and generated_factual_confidence(
                question, text, fact_ids,
                profile.get("facts", []))["tier"] != "GENERATED_FACTUAL":
            raise ValueError("ANSWER_APPROVAL_EVIDENCE_UNSUPPORTED")
        digest = _facts_digest(fact_ids, profile.get("facts", []))
        approval_id = identity("answer-approval", profile_id, key)
        existing = _rows(connection, profile_id)
        if len(existing) >= MAX_APPROVALS and all(row["id"] != approval_id for row in existing):
            raise ValueError("ANSWER_APPROVAL_LIMIT")
        approved_at = now()
        upsert(connection, m.answer_approvals, {
            "id": approval_id, "profile_id": profile_id, "question": question,
            "question_key": key, "answer_text": text, "fact_ids": list(fact_ids),
            "facts_sha256": digest, "approved_at": approved_at,
        }, replace=True)
        store._audit(connection, profile_id, "APPLICATION_ANSWER_APPROVED",
                     {"approval_id": approval_id, "fact_count": len(fact_ids)})
    return {"id": approval_id, "question": question, "question_key": key, "text": text,
            "fact_ids": list(fact_ids), "approved_at": approved_at}


def revoke_answer_approval(store, profile_id, approval_id):
    """Remove one approval; return False when this profile has no such approval."""
    table = m.answer_approvals
    with store.engine.begin() as connection:
        removed = connection.execute(delete(table).where(
            table.c.id == approval_id, table.c.profile_id == profile_id)).rowcount
        if removed:
            store._audit(connection, profile_id, "APPLICATION_ANSWER_APPROVAL_REVOKED",
                         {"approval_id": approval_id})
    return bool(removed)
