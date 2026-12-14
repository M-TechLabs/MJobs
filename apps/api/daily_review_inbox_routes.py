"""Test-mountable, profile-scoped routes for the daily review inbox.

Production wiring is intentionally owned by the API integration task. These
routes use the canonical Store query and the focused inbox selection/decision
services, and are mounted directly by synthetic integration tests.
"""

from datetime import date, datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import ProfileVersionConflict, identity
from apps.api.daily_review_inbox import (
    build_daily_review_batch,
    read_review_decisions,
    record_review_decision,
)


class DailyReviewDecisionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["REVIEWED", "SNOOZED"]
    request_id: str = Field(min_length=1, max_length=128)
    expected_profile_version: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    day: str = Field(min_length=10, max_length=10, pattern=r"^\d{4}-\d{2}-\d{2}$")
    timezone: str = Field(min_length=1, max_length=128)
    snooze_until: str | None = Field(default=None, max_length=64)


def _source_evidence(store, row: dict, profile_id: str) -> list[dict]:
    """Project original posting source/date evidence from a canonical job."""
    try:
        detail = store.job(row["id"], profile_id)
    except (NoResultFound, ValueError):
        return []
    result = []
    for posting in detail.get("postings", []):
        raw = posting.get("raw")
        raw = raw if isinstance(raw, dict) else {}
        posted_at = (raw.get("posted_at") or raw.get("date_posted") or raw.get("datePosted")
                     or detail.get("reported_posted_at"))
        source = posting.get("source")
        if isinstance(source, str) and source.strip():
            result.append({
                "source": source,
                "url": posting.get("source_url"),
                "posted_at": posted_at if isinstance(posted_at, str) else None,
            })
    return result


def _candidate_rows(store, profile_id: str) -> tuple[dict, list[dict]]:
    """Use current profile-scoped canonical jobs and current match projections."""
    profile = store.profile(profile_id)
    rows = store.jobs(profile_id=profile_id, sort="score", limit=500)
    selected = []
    seen = set()
    for source_row in rows:
        row = dict(source_row)
        job_id = row.get("id")
        if (not isinstance(job_id, str) or not job_id or job_id in seen
                or row.get("match_score") is None):
            continue
        seen.add(job_id)
        attributes = row.get("attributes")
        attributes = attributes if isinstance(attributes, dict) else {}
        evidence = _source_evidence(store, row, profile_id)
        components = row.get("match_components")
        components = components if isinstance(components, dict) else {}
        rationale = components.get("matched")
        if not isinstance(rationale, list):
            rationale = []
        missing = row.get("missing")
        unknowns = [value for value in missing if isinstance(value, str)] if isinstance(missing, list) else []
        if not evidence:
            unknowns.append("Source posting evidence is unavailable.")
        elif not any(item.get("posted_at") for item in evidence):
            unknowns.append("The source-reported posted date is unknown.")
        selected.append({
            "id": job_id,
            "title": row.get("title") or "",
            "company": row.get("company") or "",
            "match_rationale": [value for value in rationale if isinstance(value, str)],
            "source_evidence": evidence,
            "unknowns": unknowns,
            "first_matched_at": attributes.get("first_matched_at"),
            "material_changed_at": attributes.get("material_changed_at"),
            "attention_at": attributes.get("attention_at"),
        })
    return profile, selected


def _build_batch(store, profile_id: str, *, day: date, timezone: str,
                 limit: int, as_of: datetime | None = None) -> tuple[dict, dict]:
    profile, candidates = _candidate_rows(store, profile_id)
    decisions = read_review_decisions(store, profile_id, [row["id"] for row in candidates])
    options = {"day": day, "timezone_name": timezone, "limit": limit, "decisions": decisions}
    if as_of is not None:
        options["as_of"] = as_of
    batch = build_daily_review_batch(candidates, **options)
    batch["profile_version"] = profile["version"]
    return batch, {row["id"] for row in candidates}


def _request_exists(store, profile_id: str, job_id: str, request_id: str) -> bool:
    event_id = identity("daily-review-decision", profile_id, job_id, request_id)
    with store.engine.connect() as connection:
        return connection.execute(select(m.audit.c.id).where(
            m.audit.c.id == event_id,
            m.audit.c.entity_id == identity("daily-review-inbox", profile_id, job_id),
            m.audit.c.action == "DAILY_REVIEW_DECISION",
        )).first() is not None


def create_daily_review_inbox_router(store, *, clock=None) -> APIRouter:
    """Build a router against one Store; normal production mounting is held."""
    router = APIRouter()
    request_clock = clock or (lambda: datetime.now(timezone.utc))

    @router.get("/profiles/{profile_id}/daily-review-inbox")
    def daily_review_inbox(
        profile_id: str,
        day: date,
        timezone: str = Query(min_length=1, max_length=128),
        limit: int = Query(default=25, ge=1, le=100),
    ):
        try:
            batch, _ = _build_batch(store, profile_id, day=day, timezone=timezone,
                                    limit=limit, as_of=request_clock())
            return batch
        except NoResultFound:
            raise HTTPException(404, detail={"code": "DAILY_REVIEW_PROFILE_NOT_FOUND"}) from None
        except ValueError as error:
            raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID", "message": str(error)}) from None

    @router.put("/profiles/{profile_id}/daily-review-inbox/{job_id}/decision")
    def daily_review_decision(profile_id: str, job_id: str, value: DailyReviewDecisionInput):
        try:
            day = date.fromisoformat(value.day)
        except ValueError:
            raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID"}) from None
        try:
            profile = store.profile(profile_id)
            if profile["version"] != value.expected_profile_version:
                raise HTTPException(409, detail={"code": "DAILY_REVIEW_PROFILE_STALE"})
            batch, eligible_ids = _build_batch(store, profile_id, day=day,
                                               timezone=value.timezone, limit=25,
                                               as_of=request_clock())
            if job_id not in eligible_ids:
                raise HTTPException(404, detail={"code": "DAILY_REVIEW_JOB_NOT_ELIGIBLE"})
            selected_now = any(item["job_id"] == job_id for item in batch["items"])
            replay = _request_exists(store, profile_id, job_id, value.request_id)
            if not selected_now and not replay:
                raise HTTPException(404, detail={"code": "DAILY_REVIEW_JOB_NOT_SELECTED"})
            if value.status == "SNOOZED" and not value.snooze_until:
                raise HTTPException(422, detail={"code": "DAILY_REVIEW_SNOOZE_REQUIRED"})
            if value.status == "REVIEWED" and value.snooze_until is not None:
                raise HTTPException(422, detail={"code": "DAILY_REVIEW_SNOOZE_NOT_ALLOWED"})
            current_profile = store.profile(profile_id)
            if current_profile["version"] != value.expected_profile_version:
                raise HTTPException(409, detail={"code": "DAILY_REVIEW_PROFILE_STALE"})
            try:
                return record_review_decision(store, profile_id, job_id, value.status,
                                              value.request_id, snooze_until=value.snooze_until,
                                              expected_profile_version=value.expected_profile_version)
            except ProfileVersionConflict:
                raise HTTPException(409, detail={"code": "DAILY_REVIEW_PROFILE_STALE"}) from None
            except ValueError as error:
                if "already used" in str(error):
                    raise HTTPException(409, detail={"code": "DAILY_REVIEW_REQUEST_CONFLICT"}) from None
                raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID"}) from None
        except NoResultFound:
            raise HTTPException(404, detail={"code": "DAILY_REVIEW_PROFILE_OR_JOB_NOT_FOUND"}) from None
        except ValueError as error:
            raise HTTPException(422, detail={"code": "DAILY_REVIEW_REQUEST_INVALID", "message": str(error)}) from None

    return router
