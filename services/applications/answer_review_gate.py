"""Per-application answer review gate (fallback for MJ-REQ-105 / #106).

Saved profile answers never auto-fill into an application on their own.
Every fill path requires an explicit, value-free per-application review audit
record bound to the exact:
  - profile and application
  - route (id, provider, tenant, requisition, url)
  - form fingerprint
  - question id
  - question text
  - saved answer (id and canonical content/approval digest)

If any bound field is missing or differs, the review does not match and the
caller must ask for review again. No private answer text is written to audit.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re

from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import now
from services.answers.question_sensitivity import classify_question
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from services.documents.answers import match_answer_question

ACTION = "APPLICATION_ANSWER_REVIEWED"
REVIEW_VERSION = 1
_MAX_REVIEW_ROWS = 500
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_REVIEW_KEYS = frozenset({
    "version",
    "profile_id",
    "application_id",
    "route_id",
    "route_sha256",
    "form_fingerprint",
    "question_id",
    "question",
    "question_fingerprint",
    "answer_id",
    "answer_sha256",
    "reviewed_at",
})


def normalized(value) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def route_fingerprint(route) -> str | None:
    if not isinstance(route, dict):
        return None
    try:
        return hashlib.sha256(json.dumps(
            {key: route.get(key) for key in ("id", "provider", "tenant", "requisition", "url")},
            sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
        ).encode("utf-8")).hexdigest()
    except (TypeError, ValueError):
        return None


def question_fingerprint(profile_id, application_id, route_sha256, form_fingerprint,
                         question_id, question) -> str:
    payload = json.dumps({
        "profile_id": profile_id,
        "application_id": application_id,
        "route_sha256": route_sha256,
        "form_fingerprint": form_fingerprint,
        "question_id": question_id,
        "question": normalized(question),
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def answer_digest(answer) -> str | None:
    if not isinstance(answer, dict):
        return None
    confidence = answer.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        if not math.isfinite(confidence):
            return None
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
    try:
        encoded = json.dumps(
            fact, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
        )
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _answer_matches_question(answer, question, reviewed_ordinary_questions=()) -> bool:
    saved_question = answer.get("question")
    if isinstance(saved_question, str) and saved_question.strip():
        return match_answer_question(
            question, saved_question,
            reviewed_ordinary_questions=reviewed_ordinary_questions,
        ) is not None
    # Older saved answers carry no question. The review itself then names the
    # exact question, and the form must still map that question to this answer.
    return saved_question is None


def _eligible_answer(profile, question_id, question, answer_id):
    if not isinstance(question_id, str) or not _ID.fullmatch(question_id):
        return None
    if not isinstance(answer_id, str) or not _ID.fullmatch(answer_id):
        return None
    if not isinstance(question, str) or not normalized(question):
        return None
    preferences = profile.get("preferences") if isinstance(profile, dict) else None
    reviewed_ordinary_questions = (
        preferences.get("reviewed_ordinary_questions", [])
        if isinstance(preferences, dict) else []
    )
    if classify_question(question, reviewed_ordinary_questions) not in {
            "ORDINARY", "REVIEWED_ORDINARY"}:
        return None
    answers = profile.get("answers", []) if isinstance(profile, dict) else []
    if not isinstance(answers, list):
        return None
    matches = [row for row in answers
               if isinstance(row, dict) and row.get("id") == answer_id]
    if len(matches) != 1:
        return None
    answer = matches[0]
    confidence = answer.get("confidence")
    if (answer.get("verified") is not True
            or answer.get("user_approved") is not True
            or not isinstance(answer.get("text"), str) or not answer["text"].strip()
            or not isinstance(answer.get("source"), str) or not answer["source"].strip()
            or isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)
            or not 0 <= confidence <= 100):
        return None
    saved_question = answer.get("question")
    if (saved_question is not None
            and classify_question(saved_question, reviewed_ordinary_questions) not in {
                "ORDINARY", "REVIEWED_ORDINARY"}):
        return None
    if not _answer_matches_question(answer, question, reviewed_ordinary_questions):
        return None
    return answer


def _valid_review_payload(payload) -> bool:
    if not isinstance(payload, dict) or set(payload) != _REVIEW_KEYS:
        return False
    return (
        type(payload.get("version")) is int
        and payload["version"] == REVIEW_VERSION
        and isinstance(payload.get("profile_id"), str) and bool(payload["profile_id"])
        and isinstance(payload.get("application_id"), str) and bool(payload["application_id"])
        and isinstance(payload.get("route_sha256"), str)
        and bool(_HASH.fullmatch(payload["route_sha256"]))
        and isinstance(payload.get("form_fingerprint"), str)
        and bool(_HASH.fullmatch(payload["form_fingerprint"]))
        and isinstance(payload.get("question_id"), str)
        and bool(_ID.fullmatch(payload["question_id"]))
        and isinstance(payload.get("question"), str) and bool(normalized(payload["question"]))
        and isinstance(payload.get("question_fingerprint"), str)
        and bool(_HASH.fullmatch(payload["question_fingerprint"]))
        and isinstance(payload.get("answer_id"), str)
        and bool(_ID.fullmatch(payload["answer_id"]))
        and isinstance(payload.get("answer_sha256"), str)
        and bool(_HASH.fullmatch(payload["answer_sha256"]))
    )


def _current_route(connection, application):
    route_id = application.get("route_id") if isinstance(application, dict) else None
    if not isinstance(route_id, str) or not route_id:
        return None
    row = connection.execute(select(m.routes).where(
        m.routes.c.id == route_id,
    )).mappings().one_or_none()
    return dict(row) if row is not None else None


def build_review_record(*, profile_id, application_id, route, form_fingerprint,
                        question_id, question, answer, reviewed_at=None,
                        reviewed_ordinary_questions=()) -> dict:
    """Build one validated, value-free review record (also useful for pure unit tests)."""
    route_sha = route_fingerprint(route)
    if route_sha is None:
        raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
    if not isinstance(form_fingerprint, str) or not _HASH.fullmatch(form_fingerprint):
        raise ValueError("APPLICATION_ANSWER_REVIEW_INVALID")
    if not isinstance(question_id, str) or not _ID.fullmatch(question_id):
        raise ValueError("APPLICATION_ANSWER_REVIEW_INVALID")
    clean_question = normalized(question)
    if classify_question(clean_question, reviewed_ordinary_questions) not in {
            "ORDINARY", "REVIEWED_ORDINARY"}:
        raise ValueError("APPLICATION_ANSWER_REVIEW_INVALID")
    digest = answer_digest(answer)
    if digest is None or not isinstance(answer.get("id"), str) or not _ID.fullmatch(answer["id"]):
        raise ValueError("APPLICATION_ANSWER_NOT_APPROVED")
    return {
        "version": REVIEW_VERSION,
        "profile_id": profile_id,
        "application_id": application_id,
        "route_id": route.get("id"),
        "route_sha256": route_sha,
        "form_fingerprint": form_fingerprint,
        "question_id": question_id,
        "question": clean_question,
        "question_fingerprint": question_fingerprint(
            profile_id, application_id, route_sha, form_fingerprint,
            question_id, clean_question,
        ),
        "answer_id": answer["id"],
        "answer_sha256": digest,
        "reviewed_at": now() if reviewed_at is None else reviewed_at,
    }


def record_application_answer_review(store, profile_id, application_id, *,
                                     question_id, question, answer_id,
                                     form_fingerprint, route=None,
                                     connection=None) -> dict:
    """Persist one explicit per-application answer review as a value-free audit event."""
    if not isinstance(form_fingerprint, str) or not _HASH.fullmatch(form_fingerprint):
        raise ValueError("APPLICATION_ANSWER_REVIEW_INVALID")
    profile = store.profile(profile_id, connection=connection) if connection is not None else store.profile(profile_id)
    if connection is not None:
        app_row = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
        )).mappings().one_or_none()
        if app_row is None:
            raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
        application = dict(app_row)
    else:
        application = store.application(application_id)
    if application.get("profile_id") != profile_id:
        raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
    if route is None:
        if connection is not None:
            route = _current_route(connection, application)
        else:
            with store.engine.connect() as lookup:
                route = _current_route(lookup, application)
    if route is None or route.get("id") != application.get("route_id"):
        raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
    answer = _eligible_answer(profile, question_id, question, answer_id)
    if answer is None:
        raise ValueError("APPLICATION_ANSWER_NOT_APPROVED")
    payload = build_review_record(
        profile_id=profile_id,
        application_id=application_id,
        route=route,
        form_fingerprint=form_fingerprint,
        question_id=question_id,
        question=question,
        answer=answer,
        reviewed_ordinary_questions=(
            (profile.get("preferences") or {}).get("reviewed_ordinary_questions", [])
        ),
    )
    identity_keys = _REVIEW_KEYS - {"reviewed_at"}

    def write(active):
        existing = active.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
            .limit(_MAX_REVIEW_ROWS)).scalars().all()
        for row in existing:
            if isinstance(row, dict) and all(
                row.get(key) == payload[key] for key in identity_keys
            ):
                return row
        store._audit(active, application_id, ACTION, payload)
        return payload

    if connection is not None:
        return write(connection)
    with store.engine.begin() as active:
        return write(active)


def active_application_answer_reviews(store, profile_id, application_id, *,
                                      profile=None, application=None,
                                      route=None, form_fingerprint=None,
                                      connection=None) -> list[dict]:
    """Return validated per-application reviews matching the exact current context."""
    if not isinstance(form_fingerprint, str) or not _HASH.fullmatch(form_fingerprint):
        return []

    def load(active):
        current_profile = profile if profile is not None else store.profile(profile_id, connection=active)
        if application is not None:
            current_app = application
        else:
            app_row = active.execute(select(m.applications).where(
                m.applications.c.id == application_id,
            )).mappings().one_or_none()
            if app_row is None:
                return []
            current_app = dict(app_row)
        if current_app.get("profile_id") != profile_id:
            return []
        current_route = route if route is not None else _current_route(active, current_app)
        route_sha = route_fingerprint(current_route)
        if (current_route is None
                or current_route.get("id") != current_app.get("route_id")
                or route_sha is None):
            return []
        rows = active.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
            .limit(_MAX_REVIEW_ROWS)).scalars().all()
        matched = []
        for payload in rows:
            if not _valid_review_payload(payload):
                continue
            if (payload["profile_id"] != profile_id
                    or payload["application_id"] != application_id
                    or payload["route_id"] != current_route.get("id")
                    or not hmac.compare_digest(payload["route_sha256"], route_sha)
                    or not hmac.compare_digest(payload["form_fingerprint"], form_fingerprint)):
                continue
            answer = _eligible_answer(
                current_profile, payload["question_id"],
                payload["question"], payload["answer_id"],
            )
            if answer is None:
                continue
            current_qfp = question_fingerprint(
                profile_id, application_id, route_sha, form_fingerprint,
                payload["question_id"], payload["question"],
            )
            current_adigest = answer_digest(answer)
            if (current_adigest is None
                    or not hmac.compare_digest(payload["question_fingerprint"], current_qfp)
                    or not hmac.compare_digest(payload["answer_sha256"], current_adigest)):
                continue
            matched.append(payload)
        return matched

    if connection is not None:
        return load(connection)
    with store.engine.connect() as active:
        return load(active)


def review_matches_question(review, profile, *, application_id, route,
                            form_fingerprint, question_id, question_label,
                            mapping_ids=None) -> bool:
    """Return True only when this review matches every bound scope field exactly."""
    if not _valid_review_payload(review):
        return False
    if not isinstance(application_id, str) or not application_id:
        return False
    route_sha = route_fingerprint(route)
    if (route_sha is None
            or not isinstance(form_fingerprint, str)
            or not _HASH.fullmatch(form_fingerprint)):
        return False
    clean_question = normalized(question_label)
    reviewed_ordinary_questions = (
        (profile.get("preferences") or {}).get("reviewed_ordinary_questions", [])
    )
    if classify_question(clean_question, reviewed_ordinary_questions) not in {
            "ORDINARY", "REVIEWED_ORDINARY"}:
        return False
    if review["application_id"] != application_id:
        return False
    if (review["route_id"] != route.get("id")
            or not hmac.compare_digest(review["route_sha256"], route_sha)):
        return False
    if not hmac.compare_digest(review["form_fingerprint"], form_fingerprint):
        return False
    if review["question_id"] != question_id:
        return False
    if review["question"] != clean_question:
        return False
    expected_qfp = question_fingerprint(
        review["profile_id"], review["application_id"], review["route_sha256"],
        review["form_fingerprint"], question_id, clean_question,
    )
    if not hmac.compare_digest(review["question_fingerprint"], expected_qfp):
        return False
    answer = _eligible_answer(profile, question_id, clean_question, review["answer_id"])
    if answer is None:
        return False
    current_digest = answer_digest(answer)
    if current_digest is None or not hmac.compare_digest(review["answer_sha256"], current_digest):
        return False
    if mapping_ids is not None and answer["id"] not in mapping_ids:
        return False
    return True


def preflight_reviewed_answer_ids(reviews, profile, *, application_id, route,
                                  form_fingerprint, question_id, question_label,
                                  mapping_ids=None) -> set[str]:
    """Return mapped answer IDs approved by matching per-application reviews."""
    return {
        review["answer_id"] for review in (reviews or ())
        if review_matches_question(
            review, profile,
            application_id=application_id,
            route=route,
            form_fingerprint=form_fingerprint,
            question_id=question_id,
            question_label=question_label,
            mapping_ids=mapping_ids,
        )
    }


def unreviewed_answer_slots(store, application, route, profile, preflight, bindings, *,
                            owner_approved_slots=()) -> list[str]:
    """Return slots whose bound answer has no current review for this exact application.

    Reviews are re-read here, immediately before a fill, so a preflight result
    computed earlier never authorizes one. The question compared is the form's
    own label, as recorded in the preflight, because that is what was reviewed.
    """
    form_fingerprint = preflight.get("metadata_fingerprint")
    reviews = active_application_answer_reviews(
        store, application["profile_id"], application["id"], profile=profile,
        application=application, route=route, form_fingerprint=form_fingerprint,
    )
    labels = {row.get("question_id"): row.get("question")
              for row in preflight.get("mappings") or () if isinstance(row, dict)}
    owner_approved_slots = set(owner_approved_slots or ())
    return [
        slot_id for slot_id, fact in bindings.items()
        if slot_id not in owner_approved_slots
        and fact.id not in preflight_reviewed_answer_ids(
            reviews, profile, application_id=application["id"], route=route,
            form_fingerprint=form_fingerprint, question_id=slot_id,
            question_label=labels.get(slot_id) or MOCK_ANSWER_SLOTS.get(slot_id),
            mapping_ids=[fact.id],
        )
    ]


def list_application_answer_reviews(store, profile_id, application_id, *,
                                    connection=None) -> list[dict]:
    """Return value-free persisted review audit rows for one profile-owned application."""
    def load(active):
        app_row = active.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        )).mappings().one_or_none()
        if app_row is None:
            raise ValueError("APPLICATION_ANSWER_REVIEW_SCOPE_INVALID")
        rows = active.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
            .limit(_MAX_REVIEW_ROWS)).scalars().all()
        return [dict(row) for row in rows if _valid_review_payload(row)
                and row["profile_id"] == profile_id
                and row["application_id"] == application_id]

    if connection is not None:
        return load(connection)
    with store.engine.connect() as active:
        return load(active)
