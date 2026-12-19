"""Profile-scoped API for passive company-search intent capture (no outbound search)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import NoResultFound

from packages.persistence.store import ProfileVersionConflict
from services.company_discovery.search_intent import (
    read_company_search_intent, save_company_search_intent,
)


class CompanySearchIntentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    intent: dict | None


def create_company_search_intent_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/company-search-intent")
    def read_intent(profile_id: str):
        try:
            return read_company_search_intent(store, profile_id)
        except NoResultFound:
            raise HTTPException(404, detail={"code": "COMPANY_SEARCH_PROFILE_NOT_FOUND"}) from None

    @router.put("/profiles/{profile_id}/company-search-intent")
    def save_intent(profile_id: str, value: CompanySearchIntentInput):
        try:
            return save_company_search_intent(store, profile_id, value.intent, value.expected_version)
        except NoResultFound:
            raise HTTPException(404, detail={"code": "COMPANY_SEARCH_PROFILE_NOT_FOUND"}) from None
        except ValidationError:
            raise HTTPException(422, detail={"code": "COMPANY_SEARCH_INTENT_INVALID"}) from None
        except ProfileVersionConflict:
            raise HTTPException(409, detail={"code": "COMPANY_SEARCH_PROFILE_VERSION_CONFLICT"}) from None

    return router
