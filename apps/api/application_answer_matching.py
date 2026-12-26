"""Read-only application answer holds. AI answer drafting is disabled."""
from __future__ import annotations

import re

from fastapi import APIRouter, Body, HTTPException
from sqlalchemy.exc import NoResultFound

from services.answers.review import assess_answer_review, is_review_sensitive_question
from services.answers.explicit_value_policy import recognize_explicit_question
from services.applications.preflight import latest_preflight
from services.documents.ai_free_form_answer import is_restricted_draft_question
from services.documents import answers as answer_service
from services.documents.tailor import target_fingerprint


def _application_job(store, profile_id, application):
    job_id = application.get("job_id") if isinstance(application, dict) else None
    if not isinstance(job_id, str) or not job_id.strip():
        raise HTTPException(404, {"code": "ANSWER_MATCH_JOB_NOT_FOUND"})
    try:
        return store.job(job_id, profile_id)
    except (NoResultFound, KeyError, TypeError, ValueError):
        raise HTTPException(404, {"code": "ANSWER_MATCH_JOB_NOT_FOUND"}) from None


def _held_question(store, application_id, question):
    """An explicit manual draft must not stand in for a preflight answer."""
    preflight = latest_preflight(store, application_id) or {}
    # Confirmed rows move from missing to mappings. They still belong to
    # the one-use flow and cannot be regenerated as manual drafts.
    reviewed = {row["question_id"] for row in preflight.get("answer_review", [])}
    rows = list(preflight.get("missing", []))
    rows.extend(row for row in preflight.get("mappings", []) if row["question_id"] in reviewed)

    def key(text):
        return " ".join(text.casefold().split()).strip(" .?!,:;*")

    return any(key(row["question"]) == key(question) for row in rows)


def create_application_answer_matching_router(
    store, *, router_factory=None,
) -> APIRouter:
    """Build an advisory matching endpoint; selection and export remain separate."""
    router = APIRouter()

    @router.post("/profiles/{profile_id}/applications/{application_id}/answers/match")
    def match_application_answers(profile_id: str, application_id: str,
                                  payload: object = Body(...)):
        if (not isinstance(payload, dict)
                or "question" not in payload
                or set(payload) - {"question", "expected_fingerprint", "draft_with_ai"}
                or not isinstance(payload.get("question"), str)
                or not payload["question"].strip() or len(payload["question"]) > 2000):
            raise HTTPException(422, {"code": "ANSWER_MATCH_INVALID_REQUEST"})
        if ("draft_with_ai" in payload
                and type(payload["draft_with_ai"]) is not bool):
            raise HTTPException(422, {"code": "ANSWER_MATCH_INVALID_REQUEST"})
        if ("expected_fingerprint" in payload
                and (not isinstance(payload["expected_fingerprint"], str)
                     or re.fullmatch(r"[0-9a-f]{64}", payload["expected_fingerprint"]) is None)):
            raise HTTPException(422, {"code": "ANSWER_MATCH_INVALID_REVIEW_FINGERPRINT"})
        question = payload["question"].strip(" ")
        explicit_question = recognize_explicit_question(question)
        if ((is_review_sensitive_question(question) and explicit_question is None)
                or (payload.get("draft_with_ai") is True and is_restricted_draft_question(question))):
            raise HTTPException(422, {
                "code": "ANSWER_MATCH_SENSITIVE_QUESTION",
                "review_gate": {
                    "review_required": True,
                    "reason": "SENSITIVE_QUESTION",
                },
            })

        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(
                404, {"code": "ANSWER_MATCH_PROFILE_NOT_FOUND"},
            ) from None
        try:
            application = store.application(application_id)
        except NoResultFound:
            raise HTTPException(
                404, {"code": "ANSWER_MATCH_APPLICATION_NOT_FOUND"},
            ) from None
        if application["profile_id"] != profile_id:
            raise HTTPException(
                404, {"code": "ANSWER_MATCH_APPLICATION_NOT_FOUND"},
            )

        job = _application_job(store, profile_id, application)
        job_fingerprint = target_fingerprint(job)

        policy = answer_service.get_answer_confidence_policy(store, profile_id)
        answer_review = assess_answer_review(
            question,
            profile.get("answers", []),
            policy,
            expected_fingerprint=payload.get("expected_fingerprint"),
        )
        if payload.get("draft_with_ai") is True:
            if answer_review["reason"] == "CHANGED_ANSWER":
                raise HTTPException(409, {"code": "ANSWER_MATCH_CONTEXT_STALE"})
            if _held_question(store, application_id, question):
                raise HTTPException(422, {"code": "ANSWER_MATCH_HELD_QUESTION"})
            # No model selection, provider lookup or generation for any question.
            raise HTTPException(403, {"code": "ANSWER_AI_DRAFTING_DISABLED"})

        try:
            current_profile = store.profile(profile_id)
            current_application = store.application(application_id)
            current_job = _application_job(store, profile_id, current_application)
        except NoResultFound:
            raise HTTPException(
                409, {"code": "ANSWER_MATCH_CONTEXT_STALE"},
            ) from None
        if (current_application.get("profile_id") != profile_id
                or current_application.get("job_id") != job["id"]
                or current_profile.get("version") != profile.get("version")
                or target_fingerprint(current_job) != job_fingerprint):
            raise HTTPException(
                409, {"code": "ANSWER_MATCH_CONTEXT_STALE"},
            )

        current_policy = answer_service.get_answer_confidence_policy(store, profile_id)
        current_answer_review = assess_answer_review(
            question,
            current_profile.get("answers", []),
            current_policy,
            expected_fingerprint=answer_review["fingerprint"],
        )
        if current_answer_review["reason"] == "CHANGED_ANSWER":
            raise HTTPException(
                409, {"code": "ANSWER_MATCH_CONTEXT_STALE"},
            )

        # A held question has no story selection. Even a stale fingerprint
        # must neither expose story metadata nor conflict with unrelated edits.
        return {
            "profile_id": profile_id,
            "application_id": application_id,
            "question": question,
            "candidates": [],
            "review_gate": {
                "review_required": answer_review["review_required"],
                "reason": answer_review["reason"],
                "fingerprint": answer_review["fingerprint"],
            },
            "story_references": [],
        }

    return router
