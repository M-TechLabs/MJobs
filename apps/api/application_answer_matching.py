"""Read-only API for profile-scoped reusable-answer suggestions."""
from __future__ import annotations

import math
import re

from fastapi import APIRouter, Body, HTTPException
from sqlalchemy.exc import NoResultFound

from services.ai.tasks import AITask, AITaskConfiguration, AITaskRouter
from services.answers.review import assess_answer_review, is_review_sensitive_question
from services.answers.explicit_value_policy import recognize_explicit_question
from services.applications.answer_review_gate import observed_form_answer_reviews
from services.career_profile.story_bank import StoryBankError, list_stories
from services.documents.ai_free_form_answer import draft_free_form_answer
from services.documents import answers as answer_service
from services.documents.answer_confidence import (
    confidence_allowed,
    saved_match_confidence,
    unknown_confidence,
)
from services.documents.answer_approvals import (
    active_answer_approvals,
    approve_answer,
    is_answer_approved,
    revoke_answer_approval,
)
from services.documents.generated_answers import propose_generated_factual_answer
from services.documents.tailor import target_fingerprint


_EXPLANATIONS = {
    "EXACT_APPROVED": "The saved question is identical to this question.",
    "NORMALIZED_APPROVED": "The saved question differs only in case, spacing, or punctuation.",
    "STRONG_SEMANTIC": "The saved question matches a curated ordinary paraphrase.",
    "FUZZY_APPROVED": "The saved question meets the configured high-confidence wording threshold.",
}
_MAX_CANDIDATES = 3


def _candidate_matches(question, profile_answers, policy, approvals=(), field_type=None,
                       reviewed_ids=frozenset()):
    candidates = []
    if not isinstance(profile_answers, (list, tuple)):
        return candidates
    for answer in profile_answers:
        if not isinstance(answer, dict):
            continue
        answer_id = answer.get("id")
        saved_question = answer.get("question")
        answer_text = answer.get("text")
        source = answer.get("source")
        confidence = answer.get("confidence")
        if (not isinstance(answer_id, str) or not answer_id.strip()
                or not isinstance(saved_question, str) or not saved_question.strip()
                or not isinstance(answer_text, str) or not answer_text.strip()
                or not isinstance(source, str) or not source.strip()
                or answer.get("verified") is not True
                or answer.get("user_approved") is not True
                or isinstance(confidence, bool)
                or not isinstance(confidence, (int, float))
                or not 0 <= confidence <= 100
                or not math.isfinite(confidence)
                or confidence < policy["minimum_saved_answer_confidence"]
                or is_review_sensitive_question(saved_question)
                or is_review_sensitive_question(answer_text)):
            continue
        match = answer_service.match_answer_question(
            question,
            saved_question,
            minimum_confidence=policy["minimum_question_match_confidence"],
        )
        if match is None:
            continue
        tier = saved_match_confidence(match)
        if tier["tier"] not in _EXPLANATIONS:
            continue
        if not confidence_allowed(tier, policy):
            continue
        candidates.append({
            "answer_id": answer_id,
            "question": saved_question,
            "text": answer_text,
            "source": source,
            "confidence": confidence,
            "verified": True,
            "user_approved": True,
            "approved": is_answer_approved(approvals, question, answer_text),
            "method": match["method"],
            "score": match["score"],
            "explanation": _EXPLANATIONS[tier["tier"]],
            "confidence_tier": tier["tier"],
            "confidence_reason": tier["reason"],
            "review_required": answer_id not in reviewed_ids,
        })
    candidates.sort(key=lambda candidate: (
        not candidate["approved"], -candidate["score"], candidate["answer_id"]))
    return candidates[:_MAX_CANDIDATES]


def _application_job(store, profile_id, application):
    job_id = application.get("job_id") if isinstance(application, dict) else None
    if not isinstance(job_id, str) or not job_id.strip():
        raise HTTPException(404, {"code": "ANSWER_MATCH_JOB_NOT_FOUND"})
    try:
        return store.job(job_id, profile_id)
    except (NoResultFound, KeyError, TypeError, ValueError):
        raise HTTPException(404, {"code": "ANSWER_MATCH_JOB_NOT_FOUND"}) from None


def _story_reference_rows(store, profile_id):
    try:
        revisions = list_stories(store, profile_id)
    except StoryBankError:
        raise HTTPException(
            503, {"code": "ANSWER_MATCH_STORY_REFERENCES_UNAVAILABLE"},
        ) from None

    references = []
    for story in revisions:
        if not isinstance(story, dict):
            continue
        story_id = story.get("story_id")
        revision = story.get("revision")
        title = story.get("title")
        text = story.get("text")
        fingerprints = story.get("fact_fingerprints")
        fact_ids = story.get("fact_ids")
        allowed_uses = story.get("allowed_uses")
        if (not isinstance(story_id, str) or not story_id.strip()
                or type(revision) is not int or revision < 1
                or not isinstance(title, str) or not title.strip()
                or not isinstance(text, str) or not text.strip()
                or story.get("review_status") != "APPROVED"
                or story.get("reusable") is not True
                or not isinstance(allowed_uses, list)
                or "APPLICATION_ANSWER" not in allowed_uses
                or not isinstance(fact_ids, list) or not fact_ids
                or any(not isinstance(fact_id, str) or not fact_id.strip()
                       for fact_id in fact_ids)
                or not isinstance(fingerprints, list) or not fingerprints):
            continue

        fact_provenance = []
        for fingerprint in fingerprints:
            if not isinstance(fingerprint, dict):
                fact_provenance = []
                break
            fact_id = fingerprint.get("fact_id")
            fact_value = fingerprint.get("fingerprint")
            if (not isinstance(fact_id, str) or not fact_id.strip()
                    or not isinstance(fact_value, str) or not fact_value.strip()):
                fact_provenance = []
                break
            fact_provenance.append({"fact_id": fact_id, "fingerprint": fact_value})
        if (not fact_provenance
                or len(fact_provenance) != len(fact_ids)
                or {item["fact_id"] for item in fact_provenance} != set(fact_ids)):
            continue

        references.append({
            "story_id": story_id,
            "revision": revision,
            "current_revision": revision,
            "is_current": True,
            "title": title,
            "text": text,
            "allowed_use": "APPLICATION_ANSWER",
            "fact_provenance": fact_provenance,
            "review_status": "APPROVED",
        })
    return references


def _story_revision_binding(references):
    """Return the exact current story revisions represented by citations."""
    return tuple(sorted(
        (reference["story_id"], reference["revision"])
        for reference in references
    ))


def _approved_answer_inputs(profile):
    facts, answers = [], []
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
    for answer in profile.get("answers") or []:
        if (not isinstance(answer, dict)
                or answer.get("verified") is not True
                or answer.get("user_approved") is not True
                or isinstance(answer.get("confidence"), bool)
                or not isinstance(answer.get("confidence"), (int, float))
                or not 80 <= answer["confidence"] <= 100
                or not isinstance(answer.get("question"), str)
                or not answer["question"].strip()
                or is_review_sensitive_question(answer["question"])
                or not isinstance(answer.get("text"), str)
                or not answer["text"].strip()):
            continue
        answer_id = answer.get("id") or answer.get("answer_id")
        if (not isinstance(answer_id, str) or not answer_id.strip()
                or len(answer_id) > 128):
            continue
        answers.append({
            "answer_id": answer_id,
            "question": answer["question"][:2000],
            "text": answer["text"][:1000],
        })
        if len(answers) >= 20:
            break
    return facts, answers


def create_application_answer_matching_router(
    store, *, router_factory=None,
) -> APIRouter:
    """Build an advisory matching endpoint; selection and export remain separate."""
    router = APIRouter()

    def _profile_or_404(profile_id):
        try:
            return store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "ANSWER_MATCH_PROFILE_NOT_FOUND"}) from None

    @router.get("/profiles/{profile_id}/answer-approvals")
    def list_answer_approvals(profile_id: str):
        return {"approvals": active_answer_approvals(store, _profile_or_404(profile_id))}

    @router.post("/profiles/{profile_id}/answer-approvals")
    def create_answer_approval(profile_id: str, payload: object = Body(...)):
        """Record the user's deliberate approval of one exact answer."""
        if (not isinstance(payload, dict)
                or set(payload) not in ({"question", "text"}, {"question", "text", "fact_ids"})):
            raise HTTPException(422, {"code": "ANSWER_APPROVAL_INVALID"})
        _profile_or_404(profile_id)
        try:
            approval = approve_answer(store, profile_id, payload["question"], payload["text"],
                                      payload.get("fact_ids"))
        except ValueError as error:
            raise HTTPException(422, {"code": str(error)}) from None
        return {"approval": approval, "external_submission": "OFF"}

    @router.delete("/profiles/{profile_id}/answer-approvals/{approval_id}")
    def delete_answer_approval(profile_id: str, approval_id: str):
        if not revoke_answer_approval(store, profile_id, approval_id):
            raise HTTPException(404, {"code": "ANSWER_APPROVAL_NOT_FOUND"})
        return {"revoked": approval_id}

    @router.post("/profiles/{profile_id}/applications/{application_id}/answers/match")
    def match_application_answers(profile_id: str, application_id: str,
                                  payload: object = Body(...)):
        if (not isinstance(payload, dict)
                or "question" not in payload
                or set(payload) - {"question", "expected_fingerprint", "draft_with_ai", "field_type"}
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
        field_type = payload.get("field_type")
        if ("field_type" in payload
                and (not isinstance(field_type, str) or not field_type.strip()
                     or len(field_type) > 80)):
            raise HTTPException(422, {"code": "ANSWER_MATCH_INVALID_REQUEST"})
        question = payload["question"].strip()
        explicit_question = recognize_explicit_question(question)
        if is_review_sensitive_question(question) and (
                explicit_question is None or payload.get("draft_with_ai") is True):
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
        approvals = active_answer_approvals(store, profile)
        application_reviews = [
            review for review in observed_form_answer_reviews(store, profile, application)
            if review["question"] == " ".join(question.split())
        ]
        answer_review = assess_answer_review(
            question,
            profile.get("answers", []),
            policy,
            expected_fingerprint=payload.get("expected_fingerprint"),
            approvals=approvals,
            field_type=field_type,
            application_reviews=application_reviews,
        )
        matching_answer_ids = {
            match["answer_id"] for match in answer_review["matches"]
        }
        candidates = [
            candidate for candidate in _candidate_matches(
                question, profile.get("answers", []), policy, approvals, field_type,
                {review["answer_id"] for review in application_reviews})
            if candidate["answer_id"] in matching_answer_ids
        ] if matching_answer_ids else []
        story_references = _story_reference_rows(store, profile_id)

        ai_draft, ai_draft_status = None, None
        if payload.get("draft_with_ai") is True:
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
                    approved_facts, approved_answers = _approved_answer_inputs(profile)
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
                                job=job,
                                approved_facts=approved_facts,
                                approved_answers=approved_answers,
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
            approvals=active_answer_approvals(store, current_profile),
            field_type=field_type,
        )
        if current_answer_review["reason"] == "CHANGED_ANSWER":
            raise HTTPException(
                409, {"code": "ANSWER_MATCH_CONTEXT_STALE"},
            )

        # Story revisions can change independently of the application/profile/job
        # snapshot. Re-read immediately before returning so a superseded or newly
        # pending revision is never projected as current citation metadata.
        current_story_references = _story_reference_rows(
            store, profile_id,
        )
        if (_story_revision_binding(current_story_references)
                != _story_revision_binding(story_references)):
            raise HTTPException(
                409, {"code": "ANSWER_MATCH_CONTEXT_STALE"},
            )

        # Suggestions carry their confidence tier but stay advisory: only the
        # user's own review for this application clears the review gate.
        if candidates:
            answer_confidence = saved_match_confidence(candidates[0])
        else:
            answer_confidence = unknown_confidence(
                answer_review["reason"] or "NO_ELIGIBLE_SAVED_ANSWER")

        result = {
            "profile_id": profile_id,
            "application_id": application_id,
            "question": question,
            "candidates": candidates,
            "answer_confidence": answer_confidence,
            "review_gate": {
                "review_required": answer_review["review_required"],
                "reason": answer_review["reason"],
                "fingerprint": answer_review["fingerprint"],
            },
            "story_references": story_references,
        }
        if payload.get("draft_with_ai") is True:
            result["ai_draft_status"] = ai_draft_status
            result["ai_draft"] = ai_draft
        return result

    @router.post("/profiles/{profile_id}/applications/{application_id}/answers/generate-factual")
    def generate_factual_answer(profile_id: str, application_id: str,
                                payload: object = Body(...)):
        if (not isinstance(payload, dict)
                or set(payload) not in ({"question"}, {"question", "fact_ids"},
                                        {"question", "field_type"},
                                        {"question", "fact_ids", "field_type"})
                or not isinstance(payload.get("question"), str)
                or not payload["question"].strip()
                or len(payload["question"]) > 2000):
            raise HTTPException(422, {"code": "ANSWER_GENERATION_INVALID_REQUEST"})
        field_type = payload.get("field_type")
        if ("field_type" in payload
                and (not isinstance(field_type, str) or not field_type.strip()
                     or len(field_type) > 80)):
            raise HTTPException(422, {"code": "ANSWER_GENERATION_INVALID_REQUEST"})
        fact_ids = payload.get("fact_ids")
        if "fact_ids" in payload:
            if (not isinstance(fact_ids, list) or not fact_ids or len(fact_ids) > 20
                    or any(not isinstance(fact_id, str) or not fact_id.strip()
                           or len(fact_id) > 128 for fact_id in fact_ids)
                    or len(set(fact_ids)) != len(fact_ids)):
                raise HTTPException(422, {"code": "ANSWER_GENERATION_INVALID_REQUEST"})
        question = payload["question"].strip()
        explicit_question = recognize_explicit_question(question)
        if is_review_sensitive_question(question) and explicit_question is None:
            raise HTTPException(422, {
                "code": "ANSWER_GENERATION_SENSITIVE_QUESTION",
                "review_gate": {"review_required": True, "reason": "SENSITIVE_QUESTION"},
            })
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "ANSWER_MATCH_PROFILE_NOT_FOUND"}) from None
        try:
            application = store.application(application_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "ANSWER_MATCH_APPLICATION_NOT_FOUND"}) from None
        if application["profile_id"] != profile_id:
            raise HTTPException(404, {"code": "ANSWER_MATCH_APPLICATION_NOT_FOUND"})
        job = _application_job(store, profile_id, application)
        job_fingerprint = target_fingerprint(job)
        policy = answer_service.get_answer_confidence_policy(store, profile_id)
        proposal = propose_generated_factual_answer(
            question, profile.get("facts", []), policy, fact_ids=fact_ids,
            approvals=active_answer_approvals(store, profile),
            field_type=field_type)

        try:
            current_profile = store.profile(profile_id)
            current_application = store.application(application_id)
            current_job = _application_job(store, profile_id, current_application)
        except NoResultFound:
            raise HTTPException(409, {"code": "ANSWER_MATCH_CONTEXT_STALE"}) from None
        if (current_application.get("profile_id") != profile_id
                or current_application.get("job_id") != job["id"]
                or current_profile.get("version") != profile.get("version")
                or target_fingerprint(current_job) != job_fingerprint):
            raise HTTPException(409, {"code": "ANSWER_MATCH_CONTEXT_STALE"})

        return {
            "profile_id": profile_id,
            "application_id": application_id,
            "question": question,
            "generated_answer": proposal,
            "answer_confidence": proposal["answer_confidence"],
            "review_gate": {
                "review_required": True,
                "reason": (proposal["answer_confidence"]["reason"]
                           if not proposal["generated"] else "REVIEW_REQUIRED"),
            },
            "external_submission": "OFF",
        }

    return router
