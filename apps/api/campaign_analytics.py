"""Profile-scoped, read-only campaign discovery analytics API."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
import math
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
_DAILY_FUNNEL_FIELDS = (
    "qualified_matches", "applications", "responses", "interviews",
    "offers", "rejections", "withdrawals",
)
_RESPONSE_TARGETS = frozenset({
    "MOCK", "REAL", "EXTERNAL_REPORTED", "UNKNOWN",
})
_DRILLDOWN_LIST_FIELDS = (
    "search_runs", "qualified_matches", "applications",
    "responses", "interviews",
)
_LINEAGE_STATUSES = frozenset({
    "ATTRIBUTED", "MISSING", "AMBIGUOUS", "INVALID",
})
_RECORD_KINDS = frozenset({"PIPELINE_STATUS", "OBSERVED_OUTCOME"})
_QUALIFIED_MATCH_MIN_SCORE = 75.0
_CONFIGURATION_VERSION = re.compile(r"sha256:[0-9a-f]{64}")
_USER_ATTRIBUTIONS = frozenset({
    "USER_REPORTED", "EXTERNAL_USER_REPORTED", "USER_REPORTED_EMAIL",
})
_EVENT_KINDS = {
    "responses": {
        "PIPELINE_STATUS": frozenset({"RECRUITER_CONTACT"}),
        "OBSERVED_OUTCOME": frozenset({"RESPONSE", "SCREEN"}),
    },
    "interviews": {
        "PIPELINE_STATUS": frozenset({
            "INTERVIEW", "TECHNICAL_INTERVIEW", "FINAL_INTERVIEW",
        }),
        "OBSERVED_OUTCOME": frozenset({"INTERVIEW"}),
    },
    "offers": {
        "PIPELINE_STATUS": frozenset({"OFFER"}),
        "OBSERVED_OUTCOME": frozenset({"OFFER"}),
    },
    "rejections": {
        "PIPELINE_STATUS": frozenset({"REJECTED"}),
        "OBSERVED_OUTCOME": frozenset({"REJECTED"}),
    },
    "withdrawals": {
        "PIPELINE_STATUS": frozenset({"WITHDRAWN"}),
        "OBSERVED_OUTCOME": frozenset({"WITHDRAWN"}),
    },
}
_NON_CAUSAL_DISCLOSURE = re.compile(
    r"(?i)(?:\bnon[- ]?causal\b"
    r"|\bcaus(?:al(?:ly|ity)?|e|ation)\b[^.]{0,80}"
    r"\b(?:not|no|never|without|cannot)\b"
    r"|\b(?:not|no|never|without|cannot)\b[^.]{0,80}"
    r"\bcaus(?:al(?:ly|ity)?|e|ation)\b)"
)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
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


def _bound_moment(value: datetime | None) -> datetime | None:
    if value is None or not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    try:
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _response_moment(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _in_window(moment: datetime | None, start, end) -> bool:
    if moment is None:
        return False
    return (start is None or moment >= start) and (end is None or moment <= end)


def _nonnegative_int(value) -> bool:
    return type(value) is int and value >= 0


def _nonempty_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_source(value) -> bool:
    return (
        isinstance(value, str) and 1 <= len(value) <= 256
        and value == value.strip()
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _valid_target(value) -> bool:
    return isinstance(value, str) and value in _RESPONSE_TARGETS


def _valid_configuration_version(value) -> bool:
    return value is None or (
        isinstance(value, str) and _CONFIGURATION_VERSION.fullmatch(value) is not None
    )


def _valid_application_record(value, start, end) -> bool:
    if not isinstance(value, Mapping):
        return False
    return (
        _nonempty_text(value.get("application_id"))
        and _nonempty_text(value.get("job_id"))
        and _in_window(_response_moment(value.get("created_at")), start, end)
        and _nonempty_text(value.get("state"))
        and _valid_target(value.get("target"))
        and value.get("lineage_status") in _LINEAGE_STATUSES
        and _valid_configuration_version(
            value.get("campaign_configuration_version"),
        )
    )


def _valid_group_application(value, campaign_id, start, end) -> bool:
    if not _valid_application_record(value, start, end):
        return False
    if campaign_id is None:
        return (
            value["lineage_status"] != "ATTRIBUTED"
            and value.get("campaign_configuration_version") is None
        )
    return value["lineage_status"] == "ATTRIBUTED"


def _valid_configuration_snapshot(value, campaign_id) -> bool:
    if not isinstance(value, Mapping):
        return False
    source_ids = value.get("source_ids")
    if (
        value.get("id") != campaign_id
        or not _nonempty_text(value.get("name"))
        or not isinstance(value.get("criteria"), Mapping)
        or not isinstance(source_ids, list)
        or any(not _nonempty_text(source_id) for source_id in source_ids)
        or len(set(source_ids)) != len(source_ids)
        or not _nonempty_text(value.get("updated_at"))
    ):
        return False
    return True


def _valid_event_record(value, allowed_kinds, start, end) -> bool:
    if not isinstance(value, Mapping):
        return False
    record_kind = value.get("record_kind")
    kind = value.get("kind")
    return (
        _nonempty_text(value.get("event_id"))
        and _nonempty_text(value.get("application_id"))
        and isinstance(record_kind, str) and record_kind in _RECORD_KINDS
        and isinstance(kind, str) and kind in allowed_kinds.get(record_kind, ())
        and _in_window(_response_moment(value.get("occurred_at")), start, end)
        and value.get("attribution") in _USER_ATTRIBUTIONS
        and _valid_target(value.get("target"))
        and _valid_configuration_version(
            value.get("campaign_configuration_version"),
        )
    )


def _valid_local_only_counts(value) -> bool:
    if not isinstance(value, Mapping):
        return False
    if set(value) != {"applications", "responses", "interviews", "outcomes"}:
        return False
    if any(not _nonnegative_int(value.get(field)) for field in _COUNT_FIELDS):
        return False
    outcomes = value.get("outcomes")
    if not isinstance(outcomes, Mapping) or set(outcomes) != set(_OUTCOME_FIELDS):
        return False
    return all(_nonnegative_int(outcomes.get(field)) for field in _OUTCOME_FIELDS)


def _mock_target_count(records: list) -> int:
    return sum(1 for record in records if record.get("target") == "MOCK")


def _valid_match_record(value, start, end) -> bool:
    if not isinstance(value, Mapping):
        return False
    score = value.get("score")
    return (
        _nonempty_text(value.get("job_id"))
        and _in_window(_response_moment(value.get("evaluated_at")), start, end)
        and not isinstance(score, bool)
        and isinstance(score, (int, float))
        and math.isfinite(score)
        and score >= _QUALIFIED_MATCH_MIN_SCORE
    )


def _valid_search_run_record(value, start, end) -> bool:
    if not isinstance(value, Mapping):
        return False
    new_jobs = value.get("new_jobs")
    return (
        _nonempty_text(value.get("run_id"))
        and _in_window(_response_moment(value.get("finished_at")), start, end)
        and _nonempty_text(value.get("status"))
        and (new_jobs is None or _nonnegative_int(new_jobs))
        and _valid_configuration_version(
            value.get("campaign_configuration_version"),
        )
    )


def _drilldown_reconciles(
    records: list,
    count: int,
    truncated: bool,
    validate_item,
) -> bool:
    if not all(validate_item(item) for item in records):
        return False
    if truncated:
        return len(records) <= count
    return len(records) == count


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
    start_moment = _bound_moment(start_at)
    end_moment = _bound_moment(end_at)
    limitations = report.get("limitations")
    if (not isinstance(limitations, list)
            or any(not isinstance(item, str) or not item.strip() for item in limitations)
            or not limitations
            or not any(_NON_CAUSAL_DISCLOSURE.search(item) for item in limitations)):
        raise _response_invalid()
    campaigns = report.get("campaigns")
    if not isinstance(campaigns, list):
        raise _response_invalid()
    seen_groups = set()
    seen_event_ids = set()
    for group in campaigns:
        if not isinstance(group, Mapping):
            raise _response_invalid()
        campaign_id = group.get("campaign_id")
        if campaign_id is not None and not _valid_campaign_id(campaign_id):
            raise _response_invalid()
        source = group.get("source")
        if not _valid_source(source):
            raise _response_invalid()
        group_key = (campaign_id, source)
        if group_key in seen_groups:
            raise _response_invalid()
        seen_groups.add(group_key)
        coverage = group.get("attribution_coverage")
        if coverage not in _ATTRIBUTION_COVERAGE:
            raise _response_invalid()
        if campaign_id is None and coverage != "UNATTRIBUTED":
            raise _response_invalid()
        if campaign_id is not None and coverage == "UNATTRIBUTED":
            raise _response_invalid()
        campaign_name = group.get("campaign_name")
        if campaign_name is not None and not isinstance(campaign_name, str):
            raise _response_invalid()
        if campaign_id is None and campaign_name is not None:
            raise _response_invalid()
        if "source_label" in group and (
            campaign_id is None
            or not _valid_source(group.get("source_label"))
        ):
            raise _response_invalid()
        sample_sizes = group.get("sample_sizes")
        if not isinstance(sample_sizes, Mapping) or any(
            not _nonnegative_int(sample_sizes.get(field))
            for field in _SAMPLE_SIZE_FIELDS
        ):
            raise _response_invalid()
        if (sample_sizes.get("runs_with_new_job_counts")
                + sample_sizes.get("runs_missing_new_job_counts")
                != sample_sizes.get("search_runs")):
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
        if "local_only" in group:
            local_only = group["local_only"]
            if not _valid_local_only_counts(local_only):
                raise _response_invalid()
            if (local_only["applications"] > group["applications"]
                    or local_only["responses"] > group["responses"]
                    or local_only["interviews"] > group["interviews"]
                    or any(local_only["outcomes"][field] > outcomes[field]
                           for field in _OUTCOME_FIELDS)):
                raise _response_invalid()
        if campaign_id is None and sample_sizes.get("match_batches") != 0:
            raise _response_invalid()
        if sample_sizes.get("match_batches") == 0 and (
            qualified_matches is not None
            or sample_sizes.get("match_results") != 0
        ):
            raise _response_invalid()
        if sample_sizes.get("match_batches") > 0 and qualified_matches is None:
            raise _response_invalid()
        if (qualified_matches is not None
                and sample_sizes.get("match_results") < qualified_matches):
            raise _response_invalid()
        if sample_sizes.get("applications") != group.get("applications"):
            raise _response_invalid()
        if sample_sizes.get("outcome_unknown") != outcomes.get("unknown"):
            raise _response_invalid()
        deduplicated = (
            group.get("responses") + group.get("interviews")
            + outcomes.get("offers") + outcomes.get("rejections")
            + outcomes.get("withdrawals")
        )
        if sample_sizes.get("deduplicated_application_events") != deduplicated:
            raise _response_invalid()
        if (sample_sizes.get("raw_application_events")
                < sample_sizes.get("deduplicated_application_events")):
            raise _response_invalid()
        if coverage == "DISCOVERY_ONLY" and (
            sample_sizes.get("search_runs") == 0
            or sample_sizes.get("match_batches") != 0
            or qualified_matches is not None
            or any(group.get(field) != 0 for field in _COUNT_FIELDS)
            or any(outcomes.get(field) != 0 for field in _OUTCOME_FIELDS)
            or sample_sizes.get("raw_application_events") != 0
        ):
            raise _response_invalid()
        if coverage == "DISCOVERY_AND_FUNNEL" and (
            sample_sizes.get("match_batches") == 0
            and not any(group.get(field) > 0 for field in _COUNT_FIELDS)
            and not any(outcomes.get(field) > 0 for field in _OUTCOME_FIELDS)
        ):
            raise _response_invalid()
        known_new_jobs = group.get("known_new_jobs")
        if not _nonnegative_int(known_new_jobs):
            raise _response_invalid()
        discovered_jobs = group.get("discovered_jobs")
        if discovered_jobs is not None and not _nonnegative_int(discovered_jobs):
            raise _response_invalid()
        if discovered_jobs is not None and discovered_jobs != known_new_jobs:
            raise _response_invalid()
        if sample_sizes.get("search_runs") == 0:
            if discovered_jobs is not None:
                raise _response_invalid()
        elif sample_sizes.get("runs_missing_new_job_counts") == 0:
            if discovered_jobs != known_new_jobs:
                raise _response_invalid()
        elif discovered_jobs is not None:
            raise _response_invalid()
        configurations = group.get("configurations")
        if (not isinstance(configurations, list)
                or any(not isinstance(item, Mapping) for item in configurations)):
            raise _response_invalid()
        if campaign_id is None and configurations:
            raise _response_invalid()
        if any(
            not _valid_configuration_snapshot(item, campaign_id)
            for item in configurations
        ):
            raise _response_invalid()
        time_series = group.get("time_series")
        if not isinstance(time_series, list):
            raise _response_invalid()
        seen_dates = set()
        for day in time_series:
            if not isinstance(day, Mapping):
                raise _response_invalid()
            day_text = day.get("date")
            if (not _nonempty_text(day_text)
                    or _ISO_DATE.fullmatch(day_text) is None):
                raise _response_invalid()
            try:
                day_date = date.fromisoformat(day_text)
            except ValueError:
                raise _response_invalid() from None
            if ((start_moment is not None and day_date < start_moment.date())
                    or (end_moment is not None
                        and day_date > end_moment.date())):
                raise _response_invalid()
            if day_text in seen_dates:
                raise _response_invalid()
            seen_dates.add(day_text)
            if any(not _nonnegative_int(day.get(field)) for field in (
                    "search_runs", "runs_with_new_job_counts",
                    "known_new_jobs")):
                raise _response_invalid()
            if day["runs_with_new_job_counts"] > day["search_runs"]:
                raise _response_invalid()
            if (day.get("discovered_jobs") is not None
                    and not _nonnegative_int(day.get("discovered_jobs"))):
                raise _response_invalid()
            if day["search_runs"] == 0:
                if (day["runs_with_new_job_counts"] != 0
                        or day["known_new_jobs"] != 0
                        or day.get("discovered_jobs") is not None):
                    raise _response_invalid()
            elif day["runs_with_new_job_counts"] == day["search_runs"]:
                if day.get("discovered_jobs") != day["known_new_jobs"]:
                    raise _response_invalid()
            elif day.get("discovered_jobs") is not None:
                raise _response_invalid()
            if any(not _nonnegative_int(day.get(field))
                   for field in _DAILY_FUNNEL_FIELDS):
                raise _response_invalid()
            if day["search_runs"] == 0 and not any(
                    day[field] > 0 for field in _DAILY_FUNNEL_FIELDS):
                raise _response_invalid()
        if (sum(day["search_runs"] for day in time_series)
                != sample_sizes.get("search_runs")):
            raise _response_invalid()
        if (sum(day["runs_with_new_job_counts"] for day in time_series)
                != sample_sizes.get("runs_with_new_job_counts")):
            raise _response_invalid()
        if (sum(day["known_new_jobs"] for day in time_series)
                != known_new_jobs):
            raise _response_invalid()
        daily_totals = {
            field: sum(day[field] for day in time_series)
            for field in _DAILY_FUNNEL_FIELDS
        }
        if (daily_totals["qualified_matches"] != (qualified_matches or 0)
                or daily_totals["applications"] != group["applications"]
                or daily_totals["responses"] != group["responses"]
                or daily_totals["interviews"] != group["interviews"]
                or daily_totals["offers"] != outcomes["offers"]
                or daily_totals["rejections"] != outcomes["rejections"]
                or daily_totals["withdrawals"] != outcomes["withdrawals"]):
            raise _response_invalid()
        if sample_sizes.get("search_runs") == 0 and discovered_jobs is not None:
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
        search_runs_truncated = drilldown.get("search_runs_truncated")
        truncated = drilldown.get("truncated")
        if not isinstance(search_runs_truncated, bool) or not isinstance(truncated, bool):
            raise _response_invalid()
        if not _drilldown_reconciles(
            drilldown["search_runs"], sample_sizes["search_runs"],
            search_runs_truncated,
            lambda item: _valid_search_run_record(item, start_moment, end_moment),
        ):
            raise _response_invalid()
        if qualified_matches is None:
            if drilldown["qualified_matches"]:
                raise _response_invalid()
        elif not _drilldown_reconciles(
            drilldown["qualified_matches"], qualified_matches,
            truncated,
            lambda item: _valid_match_record(item, start_moment, end_moment),
        ):
            raise _response_invalid()
        if not _drilldown_reconciles(
            drilldown["applications"], group["applications"],
            truncated,
            lambda item: _valid_group_application(
                item, campaign_id, start_moment, end_moment,
            ),
        ):
            raise _response_invalid()
        application_ids = [
            record["application_id"] for record in drilldown["applications"]
        ]
        if len(set(application_ids)) != len(application_ids):
            raise _response_invalid()
        event_ids = []
        for field in ("responses", "interviews"):
            if not _drilldown_reconciles(
                drilldown[field], group[field], truncated,
                lambda item, field=field: _valid_event_record(
                    item, _EVENT_KINDS[field], start_moment, end_moment,
                ),
            ):
                raise _response_invalid()
            field_ids = [
                record["application_id"] for record in drilldown[field]
            ]
            if len(set(field_ids)) != len(field_ids):
                raise _response_invalid()
            event_ids.extend(record["event_id"] for record in drilldown[field])
        for field in ("offers", "rejections", "withdrawals"):
            if not _drilldown_reconciles(
                drilldown_outcomes[field], outcomes[field],
                truncated,
                lambda item, field=field: _valid_event_record(
                    item, _EVENT_KINDS[field], start_moment, end_moment,
                ),
            ):
                raise _response_invalid()
            field_ids = [
                record["application_id"] for record in drilldown_outcomes[field]
            ]
            if len(set(field_ids)) != len(field_ids):
                raise _response_invalid()
            event_ids.extend(
                record["event_id"] for record in drilldown_outcomes[field]
            )
        if len(set(event_ids)) != len(event_ids):
            raise _response_invalid()
        if set(event_ids) & seen_event_ids:
            raise _response_invalid()
        seen_event_ids.update(event_ids)
        if not _drilldown_reconciles(
            drilldown_outcomes["unknown"], outcomes["unknown"],
            truncated,
            lambda item: _valid_group_application(
                item, campaign_id, start_moment, end_moment,
            ),
        ):
            raise _response_invalid()
        unknown_ids = [
            record["application_id"]
            for record in drilldown_outcomes["unknown"]
        ]
        if len(set(unknown_ids)) != len(unknown_ids):
            raise _response_invalid()
        outcome_event_ids = {
            record["application_id"]
            for field in ("offers", "rejections", "withdrawals")
            for record in drilldown_outcomes[field]
        }
        if set(unknown_ids) & outcome_event_ids:
            raise _response_invalid()
        if not truncated:
            if set(unknown_ids) != set(application_ids) - outcome_event_ids:
                raise _response_invalid()
        if "local_only" in group:
            local_only = group["local_only"]
            observed = {
                "applications": _mock_target_count(drilldown["applications"]),
                "responses": _mock_target_count(drilldown["responses"]),
                "interviews": _mock_target_count(drilldown["interviews"]),
                "outcomes": {
                    field: _mock_target_count(drilldown_outcomes[field])
                    for field in _OUTCOME_FIELDS
                },
            }
            if truncated:
                checks = (
                    (local_only["applications"], observed["applications"],
                     group["applications"]),
                    (local_only["responses"], observed["responses"],
                     group["responses"]),
                    (local_only["interviews"], observed["interviews"],
                     group["interviews"]),
                ) + tuple(
                    (local_only["outcomes"][field],
                     observed["outcomes"][field], outcomes[field])
                    for field in _OUTCOME_FIELDS
                )
                if any(expected < seen or expected > total
                       for expected, seen, total in checks):
                    raise _response_invalid()
            elif local_only != observed:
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
            parsed = _DATETIME_QUERY_ADAPTER.validate_python(value)
        except ValidationError:
            raise _invalid_query() from None
        if parsed.tzinfo is not None and parsed.utcoffset() is not None:
            try:
                parsed.astimezone(timezone.utc)
            except (OverflowError, ValueError):
                raise HTTPException(
                    422, detail={"code": "CAMPAIGN_ANALYTICS_WINDOW_INVALID"},
                ) from None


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
