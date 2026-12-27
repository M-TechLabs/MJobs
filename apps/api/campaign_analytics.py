"""Profile-scoped, read-only campaign discovery analytics API."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy.exc import NoResultFound


def create_campaign_analytics_router(store) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/campaign-analytics")
    def read_campaign_analytics(
        profile_id: str,
        request: Request,
        start_at: datetime | None = Query(default=None),
        end_at: datetime | None = Query(default=None),
    ):
        from services.discovery.campaign_analytics import campaign_analytics

        selectors = {"start_at", "end_at"}
        query_keys = [key for key, _ in request.query_params.multi_items()]
        if any(key not in selectors for key in query_keys) or any(
            len(request.query_params.getlist(key)) > 1 for key in selectors
        ):
            raise HTTPException(
                422, detail={"code": "CAMPAIGN_ANALYTICS_REQUEST_INVALID"},
            )
        try:
            return campaign_analytics(
                store, profile_id, start_at=start_at, end_at=end_at,
            )
        except NoResultFound:
            raise HTTPException(
                404, detail={"code": "CAMPAIGN_ANALYTICS_PROFILE_NOT_FOUND"},
            ) from None
        except ValueError as error:
            if str(error) == "CAMPAIGN_ANALYTICS_WINDOW_INVALID":
                raise HTTPException(
                    422, detail={"code": "CAMPAIGN_ANALYTICS_WINDOW_INVALID"},
                ) from None
            raise HTTPException(
                422, detail={"code": "CAMPAIGN_ANALYTICS_REQUEST_INVALID"},
            ) from None

    return router


__all__ = ["create_campaign_analytics_router"]
