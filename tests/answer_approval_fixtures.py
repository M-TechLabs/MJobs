"""Explicit "the user reviewed these answers for this application" test setup.

Production never infers review. Tests about filling, preflight or export
mechanics opt in here to state that the user already reviewed each seeded
saved answer for the application under test. Tests of the review gate must not
use this fixture.
"""
import hashlib
from urllib.parse import urlsplit

import pytest
from sqlalchemy import select

from packages.persistence import models as m
from services.applications.answer_review_gate import (
    REVIEW_VERSION,
    answer_digest,
    question_fingerprint,
    route_fingerprint,
)
from services.applications import answer_review_gate
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.applications.preflight import build_preflight_result, persist_preflight
from services.applications.rehearsal import _ANSWER_QUESTIONS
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
    route_sha = route_fingerprint(route)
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
    # The rehearsal preview asks the same questions under its own field keys.
    preview = [{**row, "question_id": key, "question_fingerprint": question_fingerprint(
                    profile_id, application_id, key, row["question"])}
               for row in synthetic for key, question in _ANSWER_QUESTIONS.items()
               if key not in existing_questions
               and answer_approvals.question_key(question) == row["question_key"]]
    return [*synthetic, *preview, *stored]


@pytest.fixture
def seeded_answers_approved(monkeypatch):
    monkeypatch.setattr(answer_approvals, "_rows", _seeded_rows)
    monkeypatch.setattr(answer_review_gate, "_stored_answer_reviews", _seeded_reviews)


def _observed_forms(store, application, route):
    """Fingerprints of the forms this application can meet in the local fixtures."""
    from services.applications import controlled_dry_run
    from services.applications.mock_adapter import _read_questionnaire
    from services.applications.preflight import questionnaire_fingerprint
    from services.applications.rehearsal import rehearsal_form_fingerprint
    from services.discovery.pipeline import MockClient

    if route["provider"] == "mock-ats":
        parts = urlsplit(route["url"])
        origin = f"{parts.scheme}://{parts.netloc}"
        client = MockClient(origin)
        try:
            questionnaire = _read_questionnaire(client, route)
        finally:
            client.close()
        assert questionnaire is not None, "fixture form is unavailable to review"
        return [questionnaire_fingerprint(questionnaire)]
    form = controlled_dry_run.template(route["provider"])
    return [rehearsal_form_fingerprint(form["analysis"], form["template_sha256"])]


def record_approvals(store, profile_id, application_id=None, *, fingerprint=None):
    """Record the user's review of each seeded answer on each application's form.

    Unlike the fixture above these are ordinary durable reviews, so subprocess
    workers read them through the unmodified production gate. ``fingerprint``
    names the reviewed form when a test alters the one the fixture serves.
    """
    profile = store.profile(profile_id)
    applications = ([store.application(application_id)] if application_id is not None
                    else list(store.applications(profile_id)))
    for application in applications:
        application = store.application(application["id"])
        with store.engine.connect() as connection:
            route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"])).mappings().one())
        for form in ([fingerprint] if fingerprint is not None
                     else _observed_forms(store, application, route)):
            for row in _synthetic_reviews(profile_id, application["id"], profile,
                                          application, form, route):
                for question_id in _form_question_ids(route, row):
                    answer_review_gate.record_application_answer_review(
                        store, profile_id, application["id"], question_id=question_id,
                        question=row["question"], answer_id=row["answer_id"],
                        metadata_fingerprint=form)


def _form_question_ids(route, review):
    """The form's own question IDs for one reviewed answer."""
    if route["provider"] == "mock-ats":
        return [review["question_id"]]
    return [key for key, question in _ANSWER_QUESTIONS.items()
            if answer_approvals.question_key(question) == review["question_key"]]


def review_saved_answer(store, profile_id, application_id, question, answer_id,
                        *, question_id=None):
    """The user reviews one saved answer for one question on this application.

    Exports and matching compare the review with the form last observed for the
    application, so record a synthetic observation when none exists yet.
    """
    application = store.application(application_id)
    with store.engine.connect() as connection:
        fingerprint = answer_review_gate.observed_form_fingerprint(connection, application)
    if fingerprint is None:
        fingerprint = hashlib.sha256(b"synthetic observed form").hexdigest()
        persist_preflight(store, application_id, {
            "result": "UNKNOWN", "reason": "SYNTHETIC_FORM_OBSERVED",
            "observed_at": "2026-01-01T00:00:00+00:00",
            "profile_version": application["profile_version"],
            "document_version": application["document_version"],
            "route_id": application["route_id"], "metadata_fingerprint": fingerprint,
        })
    return answer_review_gate.record_application_answer_review(
        store, profile_id, application_id, question_id=question_id or answer_id,
        question=question, answer_id=answer_id, metadata_fingerprint=fingerprint)


def reviews_for(answers, question, *, question_id=None, profile_id="fixture",
                application_id="synthetic-approved-application"):
    """Validated review records of every reviewable listed answer for a question.

    For tests of pure functions that receive already validated reviews. Rows the
    production gate would refuse to record get no review here either.
    """
    label = " ".join(question.split()) if isinstance(question, str) else ""
    reviews = []
    for row in answers if isinstance(answers, (list, tuple)) else ():
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        key = question_id or row["id"]
        if answer_review_gate._eligible_answer(
                {"answers": [row]}, key, label, row["id"]) is None:
            continue
        reviews.append({
            "version": REVIEW_VERSION, "profile_id": profile_id,
            "application_id": application_id, "question_id": key, "question": label,
            "question_key": answer_approvals.question_key(label),
            "question_fingerprint": question_fingerprint(
                profile_id, application_id, key, label),
            "answer_id": row["id"], "answer_sha256": answer_digest(row),
            "text": row["text"].strip(),
        })
    return reviews


def approved_preflight(profile, route, questionnaire, document_kinds, **kwargs):
    """Preflight after the user reviewed each saved answer for this application."""
    raw = kwargs.get("review_profile_answers")
    answers = profile.get("answers", []) if raw is None else raw
    questions = questionnaire.get("questions", []) if isinstance(questionnaire, dict) else []
    kwargs.setdefault("application_answer_reviews", [
        review for question in questions
        if isinstance(question, dict) and isinstance(question.get("id"), str)
        for review in reviews_for(
            answers, question.get("label"), question_id=question["id"],
            profile_id=profile.get("id", "fixture"),
            application_id=kwargs.get("application_id") or "synthetic-approved-application")
    ])
    return build_preflight_result(profile, route, questionnaire, document_kinds, **kwargs)
