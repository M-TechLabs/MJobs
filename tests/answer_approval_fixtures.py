"""Explicit "the user reviewed these answers for this application" test setup.

Production never infers review. Tests about filling, preflight or export
mechanics opt in here to state that the user already reviewed each seeded
saved answer for the application under test. Tests of the review gate must not
use this fixture.
"""
import pytest
from sqlalchemy import select

from packages.persistence import models as m
from services.applications.answer_review_gate import (
    ACTION as REVIEW_ACTION,
    REVIEW_VERSION,
    answer_digest,
    question_fingerprint,
)
from services.applications import answer_review_gate
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.preflight import build_preflight_result
from services.answers.review import is_review_sensitive_question
from services.documents import answer_approvals


def approvals_for(answers, *questions):
    """Approval metadata records for each answer's question and mock slot."""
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
_STORED_REVIEWS = answer_review_gate._stored_answer_reviews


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


def _label_for(answer):
    saved = answer.get("question")
    if isinstance(saved, str) and saved.strip():
        return " ".join(saved.split())
    slot = MOCK_ANSWER_SLOTS.get(answer.get("id"))
    return slot if isinstance(slot, str) and slot.strip() else None


def _question_id_for(answer, label):
    normalized_label = " ".join(label.split()).casefold()
    for slot_id, slot_label in MOCK_ANSWER_SLOTS.items():
        if " ".join(slot_label.split()).casefold() == normalized_label:
            return slot_id
    answer_id = answer.get("id")
    return answer_id if isinstance(answer_id, str) and answer_id else None


def _synthetic_reviews(profile_id, application_id, profile, application,
                       metadata_fingerprint, route):
    answers = profile.get("answers", [])
    if not isinstance(answers, list):
        return []
    grouped = {}
    for row in answers:
        if (not isinstance(row, dict) or row.get("verified") is not True
                or row.get("user_approved") is not True
                or not isinstance(row.get("text"), str) or not row["text"].strip()
                or not isinstance(row.get("source"), str) or not row["source"].strip()
                or type(row.get("confidence")) not in (int, float)
                or row.get("confidence") < 80):
            continue
        label = _label_for(row)
        if not label or is_review_sensitive_question(label):
            continue
        question_id = _question_id_for(row, label)
        if not question_id:
            continue
        key = answer_approvals.question_key(label)
        grouped.setdefault((question_id, label, key), []).append(row)
    reviews = []
    # Test setup reviews are bound to the application/profile/document and
    # exact answer; route-query fixture tweaks in unrelated browser tests must
    # not require re-approving the same seeded answers.
    route_sha = None
    for (question_id, label, _key), rows in sorted(grouped.items()):
        texts = {" ".join(row["text"].split()) for row in rows}
        if len(texts) != 1:
            # Conflicting saved answers for one question remain unreviewed.
            continue
        row = rows[0]
        reviews.append({
            "version": REVIEW_VERSION,
            "profile_id": profile_id,
            "application_id": application_id,
            "profile_version": profile.get("version"),
            "document_version": application.get("document_version"),
            "route_id": application.get("route_id"),
            "route_sha256": route_sha,
            "metadata_fingerprint": metadata_fingerprint,
            "question_id": question_id,
            "question": label,
            "question_key": answer_approvals.question_key(label),
            "question_fingerprint": question_fingerprint(
                profile_id, application_id, question_id, label,
            ),
            "answer_id": row["id"],
            "answer_sha256": answer_digest(row),
            "reviewed_at": "2026-01-01T00:00:00+00:00",
        })
    return reviews


def _seeded_reviews(connection, profile_id, application_id, *, profile, application,
                    metadata_fingerprint, route):
    try:
        stored = _STORED_REVIEWS(
            connection, profile_id, application_id, profile=profile,
            application=application, metadata_fingerprint=metadata_fingerprint,
            route=route,
        )
    except Exception:
        stored = []
    if not isinstance(stored, list):
        stored = []
    existing_questions = {row.get("question_id") for row in stored
                          if isinstance(row, dict)}
    synthetic = [row for row in _synthetic_reviews(
        profile_id, application_id, profile, application,
        metadata_fingerprint, route,
    ) if row["question_id"] not in existing_questions]
    return [*synthetic, *stored]


@pytest.fixture
def seeded_answers_approved(monkeypatch):
    monkeypatch.setattr(answer_approvals, "_rows", _seeded_rows)
    monkeypatch.setattr(answer_review_gate, "_stored_answer_reviews", _seeded_reviews)


def record_approvals(store, profile_id, application_id=None):
    """Persist test setup reviews through the real audit shape for subprocesses."""
    profile = store.profile(profile_id)
    if application_id is not None:
        applications = [store.application(application_id)]
    else:
        applications = list(store.applications(profile_id))
    route_by_id = {}
    for application in applications:
        application_id = application["id"]
        if application_id not in route_by_id:
            with store.engine.connect() as connection:
                row = connection.execute(select(m.routes).where(
                    m.routes.c.id == application["route_id"])).mappings().one_or_none()
            route_by_id[application_id] = dict(row) if row is not None else None
        application_for_review = {
            **application,
            "profile_id": profile_id,
            "route_id": application["route_id"],
            "document_version": application["document_version"],
        }
        for row in _synthetic_reviews(
            profile_id, application_id, profile, application_for_review,
            None, route_by_id[application_id],
        ):
            payload = {key: value for key, value in row.items()
                       if key not in {"text", "answer_sha256", "reviewed_at"}}
            payload["answer_sha256"] = row["answer_sha256"]
            payload["reviewed_at"] = "2026-01-01T00:00:00+00:00"
            with store.engine.begin() as connection:
                existing = _STORED_REVIEWS(
                    connection, profile_id, application_id,
                    profile=profile, application=application_for_review,
                    metadata_fingerprint=None, route=route_by_id[application_id],
                )
                if any(isinstance(item, dict)
                       and item.get("question_id") == payload["question_id"]
                       and item.get("answer_id") == payload["answer_id"]
                       and item.get("profile_version") == payload["profile_version"]
                       and item.get("document_version") == payload["document_version"]
                       for item in existing):
                    continue
                store._audit(connection, application_id, REVIEW_ACTION, payload)


def approved_preflight(profile, route, questionnaire, document_kinds, **kwargs):
    """Preflight as if the user approved each listed answer for this application."""
    answers = list(profile.get("answers", []))
    questions = questionnaire.get("questions", []) if isinstance(questionnaire, dict) else []
    application_id = kwargs.get("application_id") or "synthetic-approved-application"
    profile_id = profile.get("id", "fixture")
    reviews = []
    for question in questions:
        if not isinstance(question, dict):
            continue
        question_id = question.get("id")
        label = question.get("label")
        if not isinstance(question_id, str) or not isinstance(label, str):
            continue
        requirements = question.get("requirements")
        mapping_ids = (requirements.get("answer_ids", [])
                       if isinstance(requirements, dict)
                       and isinstance(requirements.get("answer_ids"), list) else [])
        candidates = []
        for row in answers:
            if not isinstance(row, dict):
                continue
            saved = row.get("question")
            if isinstance(saved, str) and saved.strip():
                matches = " ".join(saved.split()).casefold() == " ".join(label.split()).casefold()
            else:
                matches = row.get("id") in mapping_ids or row.get("id") == question_id
            if matches:
                candidates.append(row)
        if len({(row.get("text") or "").strip() for row in candidates}) != 1:
            continue
        row = candidates[0]
        if (row.get("verified") is not True or row.get("user_approved") is not True
                or is_review_sensitive_question(label)):
            continue
        reviews.append({
            "version": REVIEW_VERSION,
            "profile_id": profile_id,
            "application_id": application_id,
            "profile_version": profile.get("version"),
            "question_id": question_id,
            "question": " ".join(label.split()),
            "question_key": answer_approvals.question_key(label),
            "question_fingerprint": question_fingerprint(
                profile_id, application_id, question_id, label,
            ),
            "answer_id": row["id"],
            "answer_sha256": answer_digest(row),
            "text": row["text"].strip(),
        })
    kwargs.setdefault("application_answer_reviews", reviews)
    return build_preflight_result(profile, route, questionnaire, document_kinds, **kwargs)
