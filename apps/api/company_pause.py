"""Profile-owned company-wide automation pause API (MJ-REQ-153, Refs #154)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import identity
from services.discovery.pause import company_pause_state, pause_company, resume_company


class CompanyPauseUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    paused: bool
    reason: str | None = None
    expected_revision: int


# Same profile/company ownership used by company tracking notes and company
# source association. Broader read-only workspace matches never grant a
# company-wide control write. The audit helper derives stable IDs from
# (action, profile, subject), so ownership reads use primary-key lookups
# instead of scanning JSON payloads on every route request.
_COMPANY_DISCOVERED_ACTION = "COMPANY_DISCOVERED"
_COMPANY_SOURCE_ENROLLED_ACTION = "COMPANY_SOURCE_ENROLLED"
_ERROR_STATUS = {
    "COMPANY_NOT_FOUND": 404,
    "COMPANY_PAUSE_REVISION_CONFLICT": 409,
    "COMPANY_ID_INVALID": 422,
    "COMPANY_PAUSE_VALUE_INVALID": 422,
    "COMPANY_PAUSE_REASON_INVALID": 422,
    "COMPANY_PAUSE_REVISION_INVALID": 422,
}


def _state_response(profile_id: str, state: dict) -> dict:
    return {
        "profile_id": profile_id,
        "company_id": state["company_id"],
        "paused": state["paused"],
        "revision": state["revision"],
        "reason": state["reason"],
        "updated_at": state["updated_at"],
    }


def _require_owned_company(store, profile_id: str, company_id: str) -> None:
    with store.engine.connect() as connection:
        if connection.execute(
            select(m.profiles.c.id).where(m.profiles.c.id == profile_id),
        ).scalar_one_or_none() is None:
            raise HTTPException(404, {"code": "PROFILE_NOT_FOUND"})
        company = connection.execute(
            select(m.companies.c.id).where(m.companies.c.id == company_id),
        ).scalar_one_or_none()
        if company is None:
            raise HTTPException(404, {"code": "COMPANY_NOT_FOUND"})
        source_ids = [
            source_id for source_id in connection.execute(
                select(m.company_sources.c.id).where(
                    m.company_sources.c.company_id == company_id,
                ),
            ).scalars()
            if isinstance(source_id, str) and source_id
        ]
        audit_ids = [
            identity("profile-audit", _COMPANY_DISCOVERED_ACTION,
                     profile_id, company_id),
            *(
                identity("profile-audit", _COMPANY_SOURCE_ENROLLED_ACTION,
                         profile_id, source_id)
                for source_id in source_ids
            ),
        ]
        association = connection.execute(
            select(m.audit.c.id).where(m.audit.c.id.in_(audit_ids)).limit(1),
        ).first()
    if association is None:
        # Unknown and foreign companies fail closed with the same refusal.
        raise HTTPException(404, {"code": "COMPANY_NOT_FOUND"})


def _raise_pause_error(error: ValueError) -> None:
    code = str(error)
    status = _ERROR_STATUS.get(code)
    if status is None:
        raise error
    raise HTTPException(status, {"code": code}) from None


def create_company_pause_router(store) -> APIRouter:
    router = APIRouter(tags=["company-pause"])
    path = "/profiles/{profile_id}/companies/{company_id}/pause"

    @router.get(path)
    def read_company_pause(profile_id: str, company_id: str):
        _require_owned_company(store, profile_id, company_id)
        with store.engine.connect() as connection:
            state = company_pause_state(connection, company_id)
        return _state_response(profile_id, state)

    @router.put(path)
    def save_company_pause(profile_id: str, company_id: str, value: CompanyPauseUpdate):
        _require_owned_company(store, profile_id, company_id)
        action = pause_company if value.paused else resume_company
        try:
            state = action(
                store, company_id,
                reason=value.reason,
                expected_revision=value.expected_revision,
            )
        except ValueError as error:
            _raise_pause_error(error)
        return _state_response(profile_id, state)

    return router
