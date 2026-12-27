"""Profile-scoped, read-only campaign discovery analytics API."""
from __future__ import annotations

from datetime import datetime
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import NoResultFound


_SELECTORS = frozenset({"start_at", "end_at"})
_ISO_WINDOW_VALUE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(?:[Tt ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]+)?)?"
    r"(?:[Zz]|[+-][0-9]{2}:?[0-9]{2})?)?"
)
_DATETIME_QUERY_ADAPTER = TypeAdapter(datetime)


def _invalid_query() -> HTTPException:
    return HTTPException(
        422, detail={"code": "CAMPAIGN_ANALYTICS_REQUEST_INVALID"},
    )


def _validate_campaign_analytics_query(request: Request) -> None:
    """Validate raw selectors before FastAPI coerces the datetime bounds."""
    items = request.query_params.multi_items()
    if any(key not in _SELECTORS for key, _ in items) or any(
        len(request.query_params.getlist(key)) > 1 for key in _SELECTORS
    ):
        raise _invalid_query()
    for _, value in items:
        if _ISO_WINDOW_VALUE.fullmatch(value) is None:
            raise _invalid_query()
        try:
            _DATETIME_QUERY_ADAPTER.validate_python(value)
        except ValidationError:
            raise _invalid_query() from None


def create_campaign_analytics_router(store) -> APIRouter:
    router = APIRouter()

    @router.get(
        "/profiles/{profile_id}/campaign-analytics",
        dependencies=[Depends(_validate_campaign_analytics_query)],
    )
    def read_campaign_analytics(
        profile_id: str,
        start_at: datetime | None = Query(default=None),
        end_at: datetime | None = Query(default=None),
    ):
        from services.discovery.campaign_analytics import campaign_analytics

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
            raise _invalid_query() from None

    return router


__all__ = ["create_campaign_analytics_router"]
