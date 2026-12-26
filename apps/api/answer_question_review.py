"""Persist exact user-approved ordinary question wording."""
from __future__ import annotations

import hashlib

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm.exc import NoResultFound

from apps.api.owner_screen import require_owner_screen_action
from packages.persistence.store import ProfileVersionConflict
from services.answers.question_sensitivity import (
    classify_question,
    is_always_held_question,
    provenanced_reviewed_ordinary_questions,
    valid_question_text,
)


class OrdinaryQuestionReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    expected_profile_version: str = Field(pattern=r"^[0-9a-f]{64}$")


def _profile_save_payload(profile: dict, preferences: dict) -> dict:
    return {
        "id": profile["id"],
        "name": profile["name"],
        "email": profile["email"],
        "contact": profile.get("contact") or {},
        "preferences": preferences,
        "answers": profile.get("answers", []),
        "facts": [{
            "id": row.get("fact_id", row.get("id")),
            "kind": row.get("kind", "skill"),
            "text": row["text"],
            "source": row["source"],
            "confidence": row["confidence"],
            "verified": row["verified"],
            "user_approved": row["user_approved"],
        } for row in profile.get("facts", [])],
    }


def create_ordinary_question_review_router(store) -> APIRouter:
    router = APIRouter(tags=["answer-question-review"])

    @router.post("/profiles/{profile_id}/answer-question-reviews/ordinary")
    def mark_question_ordinary(profile_id: str, value: OrdinaryQuestionReviewInput,
                               request: Request):
        require_owner_screen_action(request, "mark-question-ordinary")
        try:
            profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
        if profile.get("version") != value.expected_profile_version:
            raise HTTPException(409, {"code": "ANSWER_QUESTION_REVIEW_PROFILE_STALE"})

        preferences = dict(profile.get("preferences") or {})
        reviewed = preferences.get("reviewed_ordinary_questions", [])
        if not isinstance(reviewed, list) or any(type(item) is not str for item in reviewed):
            raise HTTPException(409, {"code": "ANSWER_QUESTION_REVIEW_POLICY_INVALID"})
        if not valid_question_text(value.question):
            raise HTTPException(422, {
                "code": "ANSWER_QUESTION_CANNOT_BE_MARKED_ORDINARY",
                "review_gate": {"review_required": True, "reason": "INVALID_QUESTION"},
            })
        if is_always_held_question(value.question):
            raise HTTPException(422, {
                "code": "ANSWER_QUESTION_CANNOT_BE_MARKED_ORDINARY",
                "review_gate": {"review_required": True, "reason": "SENSITIVE_QUESTION"},
            })
        effective = provenanced_reviewed_ordinary_questions(profile)
        disposition = classify_question(value.question, effective)
        if disposition == "ORDINARY":
            return {
                "profile_id": profile_id,
                "profile_version": profile["version"],
                "question_fingerprint": hashlib.sha256(value.question.encode("utf-8")).hexdigest(),
                "classification": "ORDINARY",
                "changed": False,
            }

        already_provenanced = value.question in effective
        if not already_provenanced:
            if value.question not in reviewed and len(reviewed) >= 500:
                raise HTTPException(409, {"code": "ANSWER_QUESTION_REVIEW_LIMIT_REACHED"})
            if value.question not in reviewed:
                reviewed = [*reviewed, value.question]
            preferences["reviewed_ordinary_questions"] = reviewed
            preferences.pop("reviewed_ordinary_question_proofs", None)
            try:
                version = store.save_profile(
                    _profile_save_payload(profile, preferences),
                    expected_version=value.expected_profile_version,
                    require_expected_version=True,
                    owner_screen_ordinary_questions=[value.question],
                )
            except ProfileVersionConflict:
                raise HTTPException(409, {
                    "code": "ANSWER_QUESTION_REVIEW_PROFILE_STALE",
                }) from None
        else:
            version = profile["version"]
        return {
            "profile_id": profile_id,
            "profile_version": version,
            "question_fingerprint": hashlib.sha256(value.question.encode("utf-8")).hexdigest(),
            "classification": "REVIEWED_ORDINARY",
            "changed": not already_provenanced,
        }

    return router
