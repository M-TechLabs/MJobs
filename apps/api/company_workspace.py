"""Profile-scoped read-only company workspace API."""
from fastapi import APIRouter, HTTPException, Query
from sqlalchemy.exc import NoResultFound

from services.company_discovery.company_workspace import (
    CompanyWorkspaceSourceCursorOutOfRange,
    build_company_workspace,
)


def create_company_workspace_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/companies/{company_id}/workspace")
    def company_workspace(
        profile_id: str,
        company_id: str,
        limit: int = Query(default=100, ge=1, le=100),
        cursor: str | None = Query(default=None, min_length=1, max_length=512),
    ):
        try:
            return build_company_workspace(
                store, profile_id, company_id,
                source_limit=limit, source_cursor=cursor,
            )
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "COMPANY_WORKSPACE_NOT_FOUND"},
            ) from None
        except CompanyWorkspaceSourceCursorOutOfRange:
            raise HTTPException(
                status_code=409,
                detail={"code": "COMPANY_WORKSPACE_SOURCE_CURSOR_OUT_OF_RANGE"},
            ) from None
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": str(exc)},
            ) from exc

    return router
