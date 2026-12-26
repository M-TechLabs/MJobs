"""Read-only answer holds and explicit facts-only manual drafts."""
from __future__ import annotations

import re

from fastapi import APIRouter, Body, HTTPException
from sqlalchemy.exc import NoResultFound

from services.ai.tasks import AITask, AITaskConfiguration, AITaskRouter
from services.answers.review import assess_answer_review, is_review_sensitive_question
from services.answers.explicit_value_policy import recognize_explicit_question
from services.applications.preflight import latest_preflight
from services.documents.ai_free_form_answer import draft_free_form_answer, may_draft_question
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


def _approved_draft_facts(profile):
    facts = []
    for fact in profile.get("facts") or []:
        if (not isinstance(fact, dict)
                or fact.get("verified") is not True
                or fact.get("user_approved") is not True
                or isinstance(fact.get("confidence"), bool)
                or not isinstance(fact.get("confidence"), (int, float))
                or not 80 <= fact["confidence"] <= 100
                or not isinstance(fact.get("source"), str)
                or not fact["source"].strip()
                or not isinstance(fact.get("text"), str)
                or not fact["text"].strip()):
            continue
        fact_id = fact.get("fact_id") or fact.get("id")
        if (not isinstance(fact_id, str) or not fact_id.strip()
                or len(fact_id) > 128):
            continue
        facts.append({
            "fact_id": fact_id,
            "kind": fact.get("kind") if isinstance(fact.get("kind"), str) else "fact",
            "text": fact["text"][:1000],
        })
        if len(facts) >= 50:
            break
    return facts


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
                or (payload.get("draft_with_ai") is True and not may_draft_question(question))):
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
        ai_draft, ai_draft_status = None, None
        if payload.get("draft_with_ai") is True:
            if answer_review["reason"] == "CHANGED_ANSWER":
                raise HTTPException(409, {"code": "ANSWER_MATCH_CONTEXT_STALE"})
            if _held_question(store, application_id, question):
                raise HTTPException(422, {"code": "ANSWER_MATCH_HELD_QUESTION"})
            try:
                configuration = AITaskConfiguration.from_mapping(
                    store.ai_task_settings(profile_id),
                )
                selection = configuration.for_task(AITask.FREE_FORM_ANSWERS)
            except (NoResultFound, TypeError, ValueError):
                ai_draft_status = "UNAVAILABLE"
            else:
                if selection.provider == "disabled":
                    ai_draft_status = "DISABLED"
                else:
                    approved_facts = _approved_draft_facts(profile)
                    if not approved_facts:
                        ai_draft_status = "UNAVAILABLE"
                    else:
                        try:
                            router = (
                                router_factory(configuration)
                                if router_factory is not None
                                else AITaskRouter(configuration)
                            )
                            result = draft_free_form_answer(
                                router,
                                question=question,
                                approved_facts=approved_facts,
                                timeout_seconds=20.0,
                            )
                        except Exception:
                            result = {"status": "UNAVAILABLE"}
                        if result.get("status") == "READY":
                            ai_draft_status = "READY"
                            ai_draft = {
                                "answer": result["answer"],
                                "cited_fact_ids": list(result["cited_fact_ids"]),
                                "task": AITask.FREE_FORM_ANSWERS.value,
                                "provider": selection.provider,
                                "model": selection.model,
                                "review_required": True,
                                "saved": False,
                                "approved": False,
                            }
                        else:
                            ai_draft_status = (
                                "DISABLED"
                                if result.get("status") == "DISABLED"
                                else "UNAVAILABLE"
                            )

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
        result = {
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
        if payload.get("draft_with_ai") is True:
            if _held_question(store, application_id, question):
                raise HTTPException(409, {"code": "ANSWER_MATCH_CONTEXT_STALE"})
            result["ai_draft_status"] = ai_draft_status
            result["ai_draft"] = ai_draft
        return result

    return router
