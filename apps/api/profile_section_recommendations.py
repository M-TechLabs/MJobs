"""Profile-scoped section recommendation revisions and review decisions."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from packages.persistence.profile_section_recommendations import (
    ProfileSectionRecommendationStoreError,
    create_profile_section_recommendations,
    list_profile_section_recommendations,
    record_profile_section_decisions,
)
from services.career_profile.section_recommendations import SECTIONS


class SectionTextInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    section: Literal["headline", "about", "experience", "skills"]
    before_text: str = Field(max_length=20_000)


class RecommendationCreateInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_version: int = Field(ge=0, le=2_147_483_646)
    expected_profile_version: str = Field(min_length=1, max_length=64)
    selected_goals: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(min_length=1, max_length=20)
    sections: list[SectionTextInput] = Field(min_length=4, max_length=4)
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")

    @model_validator(mode="after")
    def unique_section_inputs(self):
        if {item.section for item in self.sections} != set(SECTIONS):
            raise ValueError("All four profile sections must be supplied once")
        if len(set(self.selected_goals)) != len(self.selected_goals):
            raise ValueError("Selected goals must be unique")
        return self


class DecisionChangeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    recommendation_id: str = Field(min_length=1, max_length=128)
    decision: Literal["ACCEPTED", "REJECTED", "EDITED"]
    edited_text: str | None = Field(default=None, max_length=20_000)

    @model_validator(mode="after")
    def validate_edit(self):
        if ((self.decision == "EDITED") != (self.edited_text is not None)
                or self.decision == "EDITED" and not self.edited_text.strip()):
            raise ValueError("Edited decisions require nonempty user-authored text")
        return self


class DecisionSaveInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_version: int = Field(ge=1, le=2_147_483_646)
    changes: list[DecisionChangeInput] = Field(min_length=1, max_length=4)
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")

    @model_validator(mode="after")
    def unique_recommendations(self):
        ids = [item.recommendation_id for item in self.changes]
        if len(ids) != len(set(ids)):
            raise ValueError("Recommendation decisions must be unique")
        return self


_STATUS = {
    "PROFILE_NOT_FOUND": 404,
    "REVISION_NOT_FOUND": 404,
    "STALE_PROFILE": 409,
    "STALE_REVISION": 409,
    "REQUEST_CONFLICT": 409,
    "SELECT_GOAL_REQUIRED": 422,
    "GOAL_NOT_AVAILABLE": 422,
    "SECTION_INPUT_INVALID": 422,
    "DECISIONS_INVALID": 422,
    "INVALID_REQUEST": 422,
    "PERSISTENCE_BACKEND_UNSUPPORTED": 503,
    "READBACK_INVALID": 500,
    "READ_FAILED": 500,
    "WRITE_FAILED": 500,
}


def _invoke(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except ProfileSectionRecommendationStoreError as error:
        code = error.code if error.code in _STATUS else "READ_FAILED"
        raise HTTPException(_STATUS[code], {"code": code}) from None


def _profile(store, profile_id: str) -> dict:
    """Apply the established profile-path authorization contract: resolve the
    requested profile through Store and require its returned identity to match.
    """
    try:
        profile = store.profile(profile_id)
    except Exception:
        raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"}) from None
    if type(profile) is not dict or profile.get("id") != profile_id:
        raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"})
    return profile


def _public_row(row: dict) -> dict:
    required = {"id", "profile_id", "version", "profile_version", "goal_snapshot",
                "recommendations", "decisions", "created_at"}
    if (type(row) is not dict or not required.issubset(row)
            or type(row["profile_id"]) is not str
            or type(row["version"]) is not int or row["version"] < 1
            or type(row["profile_version"]) is not str
            or type(row["goal_snapshot"]) is not list
            or type(row["recommendations"]) is not list
            or len(row["recommendations"]) != 4
            or type(row["decisions"]) is not dict):
        raise HTTPException(500, {"code": "READBACK_INVALID"})
    ids = set()
    for item in row["recommendations"]:
        if (type(item) is not dict or item.get("section") not in SECTIONS
                or item.get("section") in ids
                or type(item.get("recommendation_id")) is not str
                or type(item.get("before_text")) is not str
                or type(item.get("after_text")) is not str
                or type(item.get("fact_ids")) is not list
                or type(item.get("supporting_facts")) is not list
                or type(item.get("missing_evidence")) is not list
                or any(type(fact_id) is not str for fact_id in item["fact_ids"])):
            raise HTTPException(500, {"code": "READBACK_INVALID"})
        if any(type(fact) is not dict or set(fact) != {"fact_id", "text"}
               or type(fact["fact_id"]) is not str or type(fact["text"]) is not str
               for fact in item["supporting_facts"]):
            raise HTTPException(500, {"code": "READBACK_INVALID"})
        if ([fact["fact_id"] for fact in item["supporting_facts"]] != item["fact_ids"]
                or item["after_text"] != "\n".join(fact["text"] for fact in item["supporting_facts"])):
            raise HTTPException(500, {"code": "READBACK_INVALID"})
        ids.add(item["section"])
    if ids != set(SECTIONS) or set(row["decisions"]) != {
            item["recommendation_id"] for item in row["recommendations"]}:
        raise HTTPException(500, {"code": "READBACK_INVALID"})
    return {key: row[key] for key in required}


def create_profile_section_recommendations_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/section-recommendations")
    def read(profile_id: str):
        _profile(store, profile_id)
        rows = _invoke(list_profile_section_recommendations, store, profile_id)
        versions = [_public_row(row) for row in rows]
        if [row["version"] for row in versions] != list(range(1, len(versions) + 1)):
            raise HTTPException(500, {"code": "READBACK_INVALID"})
        return {"profile_id": profile_id, "current": versions[-1] if versions else None,
                "versions": versions}

    @router.post("/profiles/{profile_id}/section-recommendations", status_code=201)
    def create(profile_id: str, value: RecommendationCreateInput):
        _profile(store, profile_id)
        before = {item.section: item.before_text for item in value.sections}
        row = _invoke(
            create_profile_section_recommendations, store,
            profile_id=profile_id, expected_version=value.expected_version,
            expected_profile_version=value.expected_profile_version,
            selected_goals=value.selected_goals, before=before,
            request_id=value.request_id,
        )
        return _public_row(row)

    @router.post("/profiles/{profile_id}/section-recommendations/decisions", status_code=201)
    def decide(profile_id: str, value: DecisionSaveInput):
        _profile(store, profile_id)
        row = _invoke(
            record_profile_section_decisions, store,
            profile_id=profile_id, expected_version=value.expected_version,
            changes=[item.model_dump() for item in value.changes],
            request_id=value.request_id,
        )
        return _public_row(row)

    return router
