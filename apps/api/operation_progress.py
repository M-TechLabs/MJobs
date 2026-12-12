"""Profile-scoped read API for safe persistent operation progress."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from packages.persistence import models as m
from services.operations.progress import operation_progress_read_model
from services.operations.profile_scope import operation_profile_scope


_PUBLIC_FIELDS = (
    "operation_id", "operation_type", "entity_id", "job_id", "job_label", "state", "current_step",
    "progress", "started_at", "updated_at", "completed_at", "retry_count",
    "recovery_summary", "next_attempt_at", "preparation_priority", "error_category",
)
_EVENT_REFRESH_SECONDS = 2
_EVENT_HEARTBEAT_SECONDS = 15


def _assert_profile_exists(store, profile_id: str):
    with store.engine.connect() as connection:
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
    if profile_exists is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "OPERATION_PROFILE_NOT_FOUND"},
        )


def _read_profile_progress(store, profile_id: str, limit: int):
    with store.engine.connect() as connection:
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
        if profile_exists is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "OPERATION_PROFILE_NOT_FOUND"},
            )

        rows = list(connection.execute(
            select(m.operations).where(operation_profile_scope(
                profile_id, dialect_name=store.engine.dialect.name)
            ).order_by(m.operations.c.updated_at.desc(), m.operations.c.id.desc())
            .limit(limit)
        ).mappings())
        candidates = {
            row["params"].get("job_id") for row in rows
            if row.get("kind") == "PREPARE" and isinstance(row.get("params"), dict)
            and isinstance(row["params"].get("job_id"), str)
            and 0 < len(row["params"]["job_id"]) <= 128
            and row["params"]["job_id"].isprintable()
        }
        associated_jobs = {}
        if candidates:
            job_rows = connection.execute(select(m.jobs.c.id, m.jobs.c.title, m.companies.c.name).select_from(
                m.matches.join(m.jobs, m.matches.c.job_id == m.jobs.c.id)
                .join(m.companies, m.jobs.c.company_id == m.companies.c.id)
            ).where(
                m.matches.c.profile_id == profile_id,
                m.matches.c.job_id.in_(candidates),
            ).distinct()).all()
            associated_jobs = {job.id: (job.name, job.title) for job in job_rows}

    operations = []
    for row in rows:
        # The service read model excludes raw params, error details and metadata.
        # Keep this API allowlist fixed if the internal model gains new fields.
        job_id = None
        params = row.get("params")
        candidate = params.get("job_id") if row.get("kind") == "PREPARE" and isinstance(params, dict) else None
        if isinstance(candidate, str) and candidate in associated_jobs:
            job_id = candidate
        public = operation_progress_read_model(row, job_id=job_id)
        if job_id is not None:
            company, title = associated_jobs[job_id]
            if all(isinstance(part, str) and part.strip() and part.isprintable()
                   for part in (company, title)):
                public["job_label"] = f"{company.strip()} {title.strip()}"
        operations.append({field: public[field] for field in _PUBLIC_FIELDS if field in public})
    return {"operations": operations}


async def _progress_events(store, request: Request, profile_id: str, limit: int):
    last_payload = None
    last_heartbeat = time.monotonic()
    while not await request.is_disconnected():
        payload = await asyncio.to_thread(_read_profile_progress, store, profile_id, limit)
        serialized = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        if serialized != last_payload:
            yield f"data: {serialized}\n\n"
            last_payload = serialized
            last_heartbeat = time.monotonic()
        elif time.monotonic() - last_heartbeat >= _EVENT_HEARTBEAT_SECONDS:
            yield ": keep-alive\n\n"
            last_heartbeat = time.monotonic()
        try:
            await asyncio.sleep(_EVENT_REFRESH_SECONDS)
        except asyncio.CancelledError:
            return


def create_operation_progress_router(store) -> APIRouter:
    """Create a bounded, read-only operations view owned by one profile."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/operations/progress")
    def operation_progress(profile_id: str, limit: int = Query(default=100, ge=1, le=200)):
        return _read_profile_progress(store, profile_id, limit)

    @router.get("/profiles/{profile_id}/operations/progress/events")
    def operation_progress_events(
        profile_id: str,
        request: Request,
        limit: int = Query(default=100, ge=1, le=200),
    ):
        # Validate ownership before sending streaming headers, when errors can
        # still be returned as ordinary HTTP responses.
        _assert_profile_exists(store, profile_id)
        return StreamingResponse(
            _progress_events(store, request, profile_id, limit),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return router
