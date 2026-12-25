"""Fixture-only explicit company-name confirmation endpoint."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class FixtureCompanyIdentityInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirmed_company_name: str = Field(min_length=1, max_length=200)


def create_fixture_company_identity_router(store, operation_mode):
    from services.company_discovery.fixture_identity import confirm_fixture_company_identity

    router = APIRouter()

    @router.post("/profiles/{profile_id}/jobs/{job_id}/fixture-company-identity")
    def confirm(profile_id: str, job_id: str, value: FixtureCompanyIdentityInput):
        if operation_mode != "FIXTURE":
            raise HTTPException(409, "FIXTURE_WORKSPACE_REQUIRED")
        try:
            return confirm_fixture_company_identity(
                store, profile_id, job_id, value.confirmed_company_name,
            )
        except ValueError as error:
            code = str(error)
            status = 404 if code == "FIXTURE_COMPANY_JOB_NOT_FOUND" else (
                409 if code == "FIXTURE_COMPANY_NAME_CONFIRMATION_REQUIRED" else 422)
            raise HTTPException(status, code) from None

    return router
