"""Profile-scoped, read-only campaign discovery analytics API."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import NoResultFound


_SELECTORS = frozenset({"start_at", "end_at"})
_ATTRIBUTION_COVERAGE = frozenset({
    "DISCOVERY_ONLY", "DISCOVERY_AND_FUNNEL", "UNATTRIBUTED",
})
_SAMPLE_SIZE_FIELDS = (
    "search_runs",
    "runs_with_new_job_counts",
    "runs_missing_new_job_counts",
    "match_batches",
    "match_results",
    "applications",
    "raw_application_events",
    "deduplicated_application_events",
    "outcome_unknown",
)
_COUNT_FIELDS = ("applications", "responses", "interviews")
_OUTCOME_FIELDS = ("offers", "rejections", "withdrawals", "unknown")
_DRILLDOWN_LIST_FIELDS = (
    "search_runs", "qualified_matches", "applications",
    "responses", "interviews",
)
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


def _response_invalid() -> HTTPException:
    return HTTPException(
        500, detail={"code": "CAMPAIGN_ANALYTICS_RESPONSE_INVALID"},
    )


def _scope_mismatch() -> HTTPException:
    return HTTPException(
        500, detail={"code": "CAMPAIGN_ANALYTICS_SCOPE_MISMATCH"},
    )


def _valid_campaign_id(value) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= 128
        and value == value.strip()
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _canonical_bound(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _nonnegative_int(value) -> bool:
    return type(value) is int and value >= 0


def _validate_campaign_analytics_response(
    report,
    profile_id: str,
    start_at: datetime | None,
    end_at: datetime | None,
) -> None:
    """Fail closed if the service response escapes the requested profile or scope."""
    if not isinstance(report, Mapping):
        raise _response_invalid()
    if report.get("profile_id") != profile_id:
        raise _scope_mismatch()
    window = report.get("window")
    expected_window = {
        "start_at": _canonical_bound(start_at),
        "end_at": _canonical_bound(end_at),
    }
    if not isinstance(window, Mapping) or dict(window) != expected_window:
        raise _response_invalid()
    limitations = report.get("limitations")
    if (not isinstance(limitations, list)
            or any(not isinstance(item, str) or not item.strip() for item in limitations)):
        raise _response_invalid()
    campaigns = report.get("campaigns")
    if not isinstance(campaigns, list):
        raise _response_invalid()
    for group in campaigns:
        if not isinstance(group, Mapping):
            raise _response_invalid()
        campaign_id = group.get("campaign_id")
        if campaign_id is not None and not _valid_campaign_id(campaign_id):
            raise _response_invalid()
        source = group.get("source")
        if not isinstance(source, str) or not source.strip():
            raise _response_invalid()
        coverage = group.get("attribution_coverage")
        if coverage not in _ATTRIBUTION_COVERAGE:
            raise _response_invalid()
        if campaign_id is None and coverage != "UNATTRIBUTED":
            raise _response_invalid()
        sample_sizes = group.get("sample_sizes")
        if not isinstance(sample_sizes, Mapping) or any(
            not _nonnegative_int(sample_sizes.get(field))
            for field in _SAMPLE_SIZE_FIELDS
        ):
            raise _response_invalid()
        qualified_matches = group.get("qualified_matches")
        if qualified_matches is not None and not _nonnegative_int(qualified_matches):
            raise _response_invalid()
        if any(not _nonnegative_int(group.get(field)) for field in _COUNT_FIELDS):
            raise _response_invalid()
        outcomes = group.get("outcomes")
        if not isinstance(outcomes, Mapping) or any(
            not _nonnegative_int(outcomes.get(field))
            for field in _OUTCOME_FIELDS
        ):
            raise _response_invalid()
        drilldown = group.get("drilldown")
        if not isinstance(drilldown, Mapping):
            raise _response_invalid()
        if any(not isinstance(drilldown.get(field), list)
               for field in _DRILLDOWN_LIST_FIELDS):
            raise _response_invalid()
        drilldown_outcomes = drilldown.get("outcomes")
        if not isinstance(drilldown_outcomes, Mapping) or any(
            not isinstance(drilldown_outcomes.get(field), list)
            for field in _OUTCOME_FIELDS
        ):
            raise _response_invalid()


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
            report = campaign_analytics(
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
        _validate_campaign_analytics_response(
            report, profile_id, start_at, end_at,
        )
        return report

    return router


__all__ = ["create_campaign_analytics_router"]
