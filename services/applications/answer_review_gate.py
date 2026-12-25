"""Per-application answer review bindings (MJ-REQ-105).

The owner decision is "always ask me to review; no automatic reuse". Saved or
generated answers are never reused merely because the profile marks them
approved or because an earlier question-level approval exists. Instead, the
user explicitly reviews and approves one exact saved answer for this specific
application and its current form fingerprint. Only that scoped review can
satisfy the preflight review gate and allow the fill to proceed.

Review records are value-free audit events: they bind the question text and
an exact answer digest, never the private answer value itself. A review is
scoped to one application and invalidated by a changed application, route,
form fingerprint, question wording, or answer bytes. Unrelated profile or
document revisions do not silently revoke an unchanged reviewed answer.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

from sqlalchemy import select

from packages.persistence import models as m
from services.answers.review import is_review_sensitive_question
from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS,
)
from services.documents.answer_approvals import question_key
from services.documents.answers import match_answer_question

ACTION = "APPLICATION_ANSWER_REVIEWED"
REVIEW_VERSION = 1
_MAX_REVIEW_ROWS = 500
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def normalized(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def question_fingerprint(profile_id, application_id, question_id, question):
    payload = json.dumps({
        "profile_id": profile_id,
        "application_id": application_id,
        "question_id": question_id,
        "question": normalized(question),
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def route_fingerprint(route):
    if not isinstance(route, dict):
        return None
    try:
        return hashlib.sha256(json.dumps({
            key: route.get(key) for key in ("id", "provider", "tenant", "requisition", "url")
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        return None


def answer_digest(answer):
    if not isinstance(answer, dict):
        return None
    confidence = answer.get("confidence")
    if (isinstance(confidence, (int, float))
            and not isinstance(confidence, bool)):
        confidence = float(confidence)
    fact = {
        "id": answer.get("id"),
        "question": answer.get("question"),
        "text": answer.get("text"),
        "source": answer.get("source"),
        "confidence": confidence,
        "verified": answer.get("verified"),
        "user_approved": answer.get("user_approved"),
    }
    encoded = json.dumps(fact, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _answer_matches_question(answer, question_id, question):
    saved_question = answer.get("question")
    if isinstance(saved_question, str) and saved_question.strip():
        # The user may review a saved answer for a supported paraphrase. The
        # review still binds the exact application question and answer bytes.
        return (normalized(saved_question) == normalized(question)
                or match_answer_question(question, saved_question) is not None)
    # Legacy answers have no saved question; only known fixed mock slot IDs or
    # an ID equal to the form's own question ID use that compatibility path.
    return ((answer.get("id") in MOCK_ANSWER_SLOTS or answer.get("id") == question_id)
            and normalized(question) != "")


def _eligible_answer(profile, question_id, question, answer_id):
    if (not isinstance(question_id, str) or question_id not in MOCK_ANSWER_SLOTS
            and not _ID.fullmatch(question_id)):
        return None
    if not isinstance(answer_id, str) or not _ID.fullmatch(answer_id):
        return None
    if not isinstance(question, str) or not normalized(question):
        return None
    if is_review_sensitive_question(question):
        return None
    answers = profile.get("answers", []) if isinstance(profile, dict) else []
    if not isinstance(answers, list):
        return None
    matches = [row for row in answers
               if isinstance(row, dict) and row.get("id") == answer_id]
    if len(matches) != 1:
        return None
    answer = matches[0]
    if (answer.get("verified") is not True or answer.get("user_approved") is not True
            or not isinstance(answer.get("text"), str) or not answer["text"].strip()
            or not isinstance(answer.get("source"), str) or not answer["source"].strip()
            or type(answer.get("confidence")) not in (int, float)
            or not math.isfinite(answer["confidence"])
            or not 0 <= answer["confidence"] <= 100
            or not _answer_matches_question(answer, question_id, question)):
        return None
    return answer


def _stored_answer_reviews(connection, profile_id, application_id, *, profile,
                           application, metadata_fingerprint, route):
    """Read newest review events. Tests may override this only as an explicit
    opt-in fixture; production reads durable audit events."""
    rows = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action == ACTION,
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
        .limit(_MAX_REVIEW_ROWS)).scalars().all()
    return [row for row in rows if isinstance(row, dict)]


def _validated_review(payload, profile_id, application_id, *, profile,
                      application, metadata_fingerprint, route):
    if not isinstance(payload, dict) or payload.get("version") != REVIEW_VERSION:
        return None
    # A review is bound to this application, route, question and exact answer
    # bytes. Unrelated profile/document revisions keep it valid; changing the
    # reviewed answer, question, route or form invalidates it below.
    if (payload.get("profile_id") != profile_id
            or payload.get("application_id") != application_id
            or payload.get("route_id") != application.get("route_id")):
        return None
    # Missing evidence on either side never matches: a review always names the
    # exact form and route the user saw.
    if (not isinstance(metadata_fingerprint, str) or not _HASH.fullmatch(metadata_fingerprint)
            or payload.get("metadata_fingerprint") != metadata_fingerprint):
        return None
    expected_route_sha = route_fingerprint(route)
    stored_route_sha = payload.get("route_sha256")
    if expected_route_sha is None or stored_route_sha != expected_route_sha:
        return None
    question_id = payload.get("question_id")
    question = payload.get("question")
    answer_id = payload.get("answer_id")
    answer_sha = payload.get("answer_sha256")
    if (not isinstance(question_id, str) or not question_id
            or not isinstance(question_sha := payload.get("question_fingerprint"), str)
            or not _HASH.fullmatch(question_sha)
            or question_sha != question_fingerprint(
                profile_id, application_id, question_id, question)
            or not isinstance(answer_sha, str) or not _HASH.fullmatch(answer_sha)):
        return None
    answer = _eligible_answer(profile, question_id, question, answer_id)
    if answer is None or answer_digest(answer) != answer_sha:
        return None
    return {
        "version": REVIEW_VERSION,
        "question_id": question_id,
        "question": normalized(question),
        "question_key": question_key(question),
        "question_fingerprint": question_sha,
        "answer_id": answer_id,
        "answer_sha256": answer_sha,
        "text": answer["text"].strip(),
        "profile_id": profile_id,
        "application_id": application_id,
        "profile_version": profile["version"],
        "document_version": application["document_version"],
        "route_id": application["route_id"],
        "route_sha256": stored_route_sha,
        "metadata_fingerprint": payload.get("metadata_fingerprint"),
        "reviewed_at": payload.get("reviewed_at"),
    }


def _current_route(connection, application):
    row = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"])).mappings().one_or_none()
    return dict(row) if row is not None else None


def observed_form_fingerprint(connection, application):
    """Fingerprint of the last form observed for this application's route."""
    payload = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    if not isinstance(payload, dict) or payload.get("route_id") != application["route_id"]:
        return None
    return payload.get("metadata_fingerprint")


def active_application_answer_reviews(store, profile_id, application_id, *,
                                      metadata_fingerprint, profile=None,
                                      application=None, route=None, connection=None):
    """Return validated per-application answer reviews for one exact form.

    ``metadata_fingerprint`` names the form about to use the answers; without
    one, no review applies. The application's stored route is used when the
    caller does not supply the route it is about to open.
    """
    if connection is None:
        with store.engine.connect() as owned:
            return active_application_answer_reviews(
                store, profile_id, application_id,
                metadata_fingerprint=metadata_fingerprint, profile=profile,
                application=application, route=route, connection=owned)
    if not isinstance(metadata_fingerprint, str) or not _HASH.fullmatch(metadata_fingerprint):
        return []
    if profile is None:
        profile = store.profile(profile_id)
    if application is None:
        application = store.application(application_id)
    if application.get("profile_id") != profile_id:
        return []
    if route is None:
        route = _current_route(connection, application)
    raw = _stored_answer_reviews(
        connection, profile_id, application_id, profile=profile,
        application=application, metadata_fingerprint=metadata_fingerprint,
        route=route,
    )
    selected = {}
    for payload in raw:
        review = _validated_review(
            payload, profile_id, application_id, profile=profile,
            application=application, metadata_fingerprint=metadata_fingerprint,
            route=route,
        )
        if review is not None and review["question_id"] not in selected:
            selected[review["question_id"]] = review
    return [selected[key] for key in sorted(selected)]


def observed_form_answer_reviews(store, profile, application, *, connection=None):
    """Validated reviews for the form last observed for this application."""
    if connection is None:
        with store.engine.connect() as owned:
            return observed_form_answer_reviews(
                store, profile, application, connection=owned)
    return active_application_answer_reviews(
        store, profile["id"], application["id"], profile=profile,
        application=application, connection=connection,
        metadata_fingerprint=observed_form_fingerprint(connection, application))


def record_application_answer_review(store, profile_id, application_id, *,
                                     question_id, question, answer_id,
                                     metadata_fingerprint, route=None,
                                     connection=None):
    """Persist one explicit per-application review (audit payload is value-free)."""
    if not isinstance(metadata_fingerprint, str) or not _HASH.fullmatch(metadata_fingerprint):
        raise ValueError("APPLICATION_ANSWER_REVIEW_INVALID")
    profile = store.profile(profile_id)
    application = store.application(application_id)
    if application.get("profile_id") != profile_id:
        raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
    if route is None:
        with store.engine.connect() as lookup:
            route = _current_route(lookup, application)
    if route_fingerprint(route) is None:
        raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
    answer = _eligible_answer(profile, question_id, question, answer_id)
    if answer is None:
        raise ValueError("APPLICATION_ANSWER_NOT_APPROVED")
    payload = {
        "version": REVIEW_VERSION,
        "profile_id": profile_id,
        "application_id": application_id,
        "profile_version": profile["version"],
        "document_version": application["document_version"],
        "route_id": application["route_id"],
        "route_sha256": route_fingerprint(route),
        "metadata_fingerprint": metadata_fingerprint,
        "question_id": question_id,
        "question": normalized(question),
        "question_key": question_key(question),
        "question_fingerprint": question_fingerprint(
            profile_id, application_id, question_id, question),
        "answer_id": answer_id,
        "answer_sha256": answer_digest(answer),
        "reviewed_at": None,
    }
    from packages.persistence.store import now

    payload["reviewed_at"] = now()

    def write(active):
        existing = active.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
            .limit(_MAX_REVIEW_ROWS)).scalars().all()
        for row in existing:
            if isinstance(row, dict) and {key: row.get(key) for key in set(payload) - {"reviewed_at"}} == {
                    key: payload[key] for key in set(payload) - {"reviewed_at"}}:
                return
        store._audit(active, application_id, ACTION, payload)

    if connection is not None:
        write(connection)
    else:
        with store.engine.begin() as active:
            write(active)
    return payload


def review_approves_question(review, profile, question_id, question_label, mapping_ids=None):
    """Return True only when this validated review selects this exact question/answer."""
    if not isinstance(review, dict):
        return False
    review_question_id = review.get("question_id")
    alias = (review_question_id != question_id
             and review_question_id == review.get("answer_id"))
    if (not isinstance(review_question_id, str)
            or (review_question_id != question_id and not alias)
            or normalized(review.get("question")) != normalized(question_label)
            or review.get("question_fingerprint") != question_fingerprint(
                review.get("profile_id"), review.get("application_id"),
                review_question_id, question_label)):
        return False
    answer = _eligible_answer(profile, review_question_id, question_label,
                              review.get("answer_id"))
    if answer is None:
        return False
    if review.get("answer_sha256") != answer_digest(answer):
        return False
    if mapping_ids is not None and answer["id"] not in mapping_ids:
        return False
    return True


def preflight_reviewed_answer_ids(reviews, profile, question_id, question_label, mapping_ids):
    """Mapped answer IDs that these validated reviews approve for one question."""
    return {
        review["answer_id"] for review in reviews or ()
        if review_approves_question(review, profile, question_id, question_label, mapping_ids)
    }
