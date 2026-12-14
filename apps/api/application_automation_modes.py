"""Profile-scoped selection/readback for application automation modes."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence.application_automation_modes import (
    ApplicationAutomationModeError,
    read_application_automation_mode,
    set_application_automation_mode,
)


class ModeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: Literal["MANUAL", "ASSISTED", "REVIEW_BEFORE_SUBMIT", "AUTO_SUBMIT"]
    expected_revision: int = Field(ge=0)
    request_id: str = Field(min_length=1, max_length=128,
                            pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def _invoke(operation):
    try:
        return operation()
    except NoResultFound:
        raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None
    except ApplicationAutomationModeError as error:
        status = (422 if error.code.endswith(("_INVALID", "_REQUEST"))
                  else 409)
        raise HTTPException(status, {"code": error.code}) from None
    except IntegrityError:
        raise HTTPException(409, {
            "code": "APPLICATION_AUTOMATION_MODE_CHANGED_CONCURRENTLY",
        }) from None


def create_application_automation_modes_router(store) -> APIRouter:
    router = APIRouter(tags=["application-automation-modes"])
    path = "/profiles/{profile_id}/applications/{application_id}/automation-mode"

    @router.get(path)
    def read_mode(profile_id: str, application_id: str):
        return _invoke(lambda: read_application_automation_mode(
            store, profile_id, application_id))

    @router.put(path)
    def set_mode(profile_id: str, application_id: str, value: ModeSelection):
        return _invoke(lambda: set_application_automation_mode(
            store, profile_id, application_id,
            mode=value.mode,
            expected_revision=value.expected_revision,
            request_id=value.request_id,
        ))

    return router
