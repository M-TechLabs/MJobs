"""Explicit "the user approved these answers" setup for tests of other behaviour.

Production never infers approval. Tests that are about filling, preflight or
export mechanics opt in here to state that the user already approved each seeded
saved answer for its own question. Tests of the approval gate must not use it.
"""
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.preflight import build_preflight_result
from services.answers.review import is_review_sensitive_question
from services.documents import answer_approvals


def approvals_for(answers, *questions):
    """Approval records for each answer's question, mock slot and any extra questions."""
    records = []
    for row in answers or []:
        if not isinstance(row, dict) or not isinstance(row.get("text"), str):
            continue
        slot = MOCK_ANSWER_SLOTS.get(row.get("id"))
        for question in (row.get("question"), slot, *questions):
            key = answer_approvals.question_key(question)
            if key:
                records.append({"question_key": key, "question": question,
                                "text": row["text"].strip(), "fact_ids": []})
    return records


_STORED_ROWS = answer_approvals._rows


def _seeded_rows(connection, profile_id):
    try:
        stored = [dict(row) for row in _STORED_ROWS(connection, profile_id)]
    except AttributeError:  # fake connections in path tests hold no approvals
        stored = []
    versions = m.profile_versions
    answers = connection.execute(select(versions.c.answers).join(
        m.profiles, (m.profiles.c.id == versions.c.profile_id)
        & (m.profiles.c.version == versions.c.version),
    ).where(m.profiles.c.id == profile_id)).scalar_one_or_none()
    digest = answer_approvals._facts_digest([], [])
    records = {(record["question_key"], record["text"]): record
               for record in approvals_for([
                   row for row in answers or []
                   # Only reusable answers could ever be approved by a user.
                   if isinstance(row, dict) and row.get("verified") is True
                   and row.get("user_approved") is True
                   and (row.get("confidence") or 0) >= 80])}
    decided = {row["question_key"] for row in stored}
    return stored + [{"id": f"{key}|{_text}", "question": record["question"], "question_key": key,
             "answer_text": record["text"], "fact_ids": [], "facts_sha256": digest,
             "approved_at": "2026-01-01T00:00:00+00:00"}
            for (key, _text), record in sorted(records.items())
            # One approval exists per question, so conflicting texts stay unapproved.
            if key not in decided and sum(other == key for other, _ in records) == 1]


@pytest.fixture
def seeded_answers_approved(monkeypatch):
    monkeypatch.setattr(answer_approvals, "_rows", _seeded_rows)


def record_approvals(store, profile_id):
    """Approve each seeded answer through the real service, for separate processes."""
    for answer in store.profile(profile_id).get("answers", []):
        question = answer.get("question") or MOCK_ANSWER_SLOTS.get(answer.get("id"))
        if question and not is_review_sensitive_question(question):
            answer_approvals.approve_answer(store, profile_id, question, answer["text"])


def approved_preflight(profile, route, questionnaire, document_kinds, **kwargs):
    """Preflight as if the user approved each listed answer for each asked question."""
    answers = [*profile.get("answers", []),
               *[row for row in kwargs.get("review_profile_answers") or []
                 if isinstance(row, dict)]]
    questions = questionnaire.get("questions", []) if isinstance(questionnaire, dict) else []
    kwargs.setdefault("answer_approvals", [
        approval for item in questions
        for approval in approvals_for(answers, item.get("label"))])
    return build_preflight_result(profile, route, questionnaire, document_kinds, **kwargs)
