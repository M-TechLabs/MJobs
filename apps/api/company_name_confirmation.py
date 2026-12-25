"""Profile/job-scoped exact company-name confirmation for cover letters."""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from apps.api.job_tasks import profile_job_authority
from packages.persistence import models as m
from services.company_discovery.domains import confirm_company_name


class CompanyNameConfirmationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed_company_name: str = Field(min_length=1, max_length=200)


_ERROR_STATUS = {
    "COMPANY_NAME_CONFIRMATION_PROFILE_NOT_FOUND": 404,
    "COMPANY_NAME_CONFIRMATION_COMPANY_NOT_FOUND": 404,
    "COMPANY_NAME_CONFIRMATION_JOB_INVALID": 409,
    "COMPANY_NAME_CONFIRMATION_REQUIRED": 409,
    "COMPANY_NAME_CONFIRMATION_INVALID": 422,
    "COMPANY_NAME_CONFIRMATION_NAME_INVALID": 422,
    "COMPANY_NAME_CONFIRMATION_NOT_VERIFIED": 409,
}


def _not_found():
    raise HTTPException(404, {"code": "COMPANY_NAME_CONFIRMATION_NOT_FOUND"})


def _valid_scope_id(value: str) -> bool:
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and len(value) <= 128)


def create_company_name_confirmation_router(store) -> APIRouter:
    """Confirm the exact current company name for a profile-owned job's company."""
    router = APIRouter()

    @router.post("/profiles/{profile_id}/jobs/{job_id}/company-name-confirmation")
    def confirm(profile_id: str, job_id: str, value: CompanyNameConfirmationInput,
                request: Request):
        selected = request.headers.get("X-Profile-ID")
        if (not _valid_scope_id(profile_id) or not _valid_scope_id(job_id)
                or (selected is not None and selected != profile_id)):
            _not_found()
        try:
            with store.engine.begin() as connection:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                if not profile_job_authority(connection, profile_id, job_id):
                    _not_found()
                row = connection.execute(select(
                    m.jobs.c.id, m.jobs.c.company_id,
                ).where(m.jobs.c.id == job_id)).mappings().one_or_none()
                if row is None:
                    _not_found()
                result = confirm_company_name(
                    store, row["company_id"], value.confirmed_company_name,
                    profile_id=profile_id, job_id=job_id, connection=connection,
                )
        except HTTPException:
            raise
        except ValueError as error:
            code = str(error)
            status = _ERROR_STATUS.get(code, 409)
            raise HTTPException(status, {
                "code": code if code in _ERROR_STATUS else "COMPANY_NAME_CONFIRMATION_INVALID",
            }) from None
        return {"profile_id": profile_id, "job_id": job_id, **result}

    return router
