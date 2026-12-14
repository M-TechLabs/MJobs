"""Profile-scoped read API for safe persistent operation progress."""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import String, and_, cast, func, or_, select

from packages.persistence import models as m
from services.operations.progress import operation_progress_read_model
from services.operations.profile_scope import operation_profile_scope
from services.discovery.browser_diagnostic import browser_diagnostic_parent_hint


_PUBLIC_FIELDS = (
    "operation_id", "operation_type", "entity_id", "job_id", "job_label", "state", "current_step",
    "progress", "started_at", "updated_at", "completed_at", "retry_count",
    "recovery_summary", "next_attempt_at", "preparation_priority", "error_category", "collection_budget",
    "browser_diagnostic_available",
)
_EVENT_REFRESH_SECONDS = 2
_EVENT_HEARTBEAT_SECONDS = 15
_TERMINAL_STATES = {"COMPLETED", "FAILED", "BLOCKED", "CANCELLED", "DEAD_LETTERED", "DISCARDED"}
_STOP_REASONS = {
    "SUCCESS_ARTIFACT_VERIFIED", "OUTPUT_EMPTY", "COUNT_MISMATCH", "COUNT_UNKNOWN", "TAIL_MISMATCH",
    "STRUCTURE_INVALID", "SOURCE_CHANGED", "PAGE_BUDGET_EXHAUSTED", "SOURCE_DISABLED",
    "SOURCE_BACKOFF", "SOURCE_COOLDOWN", "SOURCE_NO_VALID_JOBS", "SOURCE_INVALID_JOB",
    "SOURCE_DUPLICATE_JOB_ID", "COMPANY_SOURCE_DISABLED", "COMPANY_ATS_JOB_TENANT_MISMATCH",
    "COMPANY_ATS_BINDING_REVIEW_REQUIRED", "SOURCE_COMPANY_IDENTITY_REVIEW_REQUIRED",
    "SOURCE_COMPANY_IDENTITY_CONFLICT", "COMPLETED", "CANCELLED", "FAILED", "BLOCKED",
    "OPERATION_TIMEOUT", "OPERATION_CONTROL_UNAVAILABLE", "CANCEL_REQUESTED",
    # These are durable public codes: BrowserCollection transport failures are
    # categorized before terminal audit persistence, while the remaining fixed
    # source codes pass the bounded collection boundary.
    "NETWORK_ERROR", "SOURCE_UNAVAILABLE", "SOURCE_PAYLOAD_INVALID", "SOURCE_PAYLOAD_LIMIT",
    "PAGE_BUDGET_REQUIRED", "COLLECTION_CONTRACT_REQUIRED", "SOURCE_BLOCKED",
    "SOURCE_ROUTE_IDENTITY_CONFLICT",
}
_VALIDATION_CODES = {"OUTPUT_VALID", "OUTPUT_EMPTY", "COUNT_MISMATCH", "COUNT_UNKNOWN", "TAIL_MISMATCH", "STRUCTURE_INVALID"}
_NONPASSING_VALIDATION_CODES = {
    "OUTPUT_EMPTY", "COUNT_MISMATCH", "COUNT_UNKNOWN", "TAIL_MISMATCH", "STRUCTURE_INVALID",
}


_MAX_COLLECTION_MS = 660_000  # 600s operation limit plus bounded finalization allowance.


def _json_path(column, *path):
    value = column
    for key in path:
        value = value[key]
    return value


def _json_type(column, path, dialect_name):
    if dialect_name == "sqlite":
        return func.json_type(column, "$" + "".join(f".{key}" for key in path))
    if dialect_name == "postgresql":
        return func.json_typeof(_json_path(column, *path))
    raise ValueError("Collection receipt projection requires SQLite or PostgreSQL")


def _json_text(column, path):
    return cast(_json_path(column, *path).as_string(), String)


def _json_number_text(column, path):
    return cast(_json_path(column, *path).as_string(), String)


def _strict_integer(value, value_type, dialect_name, *, maximum):
    expected = "integer" if dialect_name == "sqlite" else "number"
    if value_type != expected or not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        return None
    parsed = int(value)
    return parsed if 0 <= parsed <= maximum else None


def _safe_budget_receipt(event, *, operation, dialect_name):
    """Project only fixed-enum and bounded scalar columns from a current receipt."""
    if event["state_type"] != ("text" if dialect_name == "sqlite" else "string") \
            or event["state"] != operation["state"]:
        return None
    if event["attempt_count"] != str(operation["attempt_count"]):
        return None
    if event["budget_type"] != "object":
        return None
    stop_reason = event["stop_reason"]
    if (event["stop_type"] != ("text" if dialect_name == "sqlite" else "string")
            or not isinstance(stop_reason, str) or stop_reason not in _STOP_REASONS):
        return None
    elapsed = _strict_integer(event["elapsed"], event["elapsed_type"], dialect_name,
                              maximum=_MAX_COLLECTION_MS)
    maximum = _strict_integer(event["max_pages"], event["max_pages_type"], dialect_name, maximum=100)
    consumed = _strict_integer(event["pages_consumed"], event["pages_consumed_type"], dialect_name,
                               maximum=100)
    if elapsed is None or maximum is None or maximum < 1 or consumed is None or consumed > maximum:
        return None
    result_type = event["result_type"]
    clean_result = None
    if result_type == "object":
        code = event["result_code"]
        if (event["result_code_type"] != ("text" if dialect_name == "sqlite" else "string")
                or not isinstance(code, str) or code not in _VALIDATION_CODES):
            return None
        observed_type = event["observed_type"]
        observed = None
        if observed_type == "null":
            if code not in {"COUNT_UNKNOWN", "STRUCTURE_INVALID"}:
                return None
        else:
            observed = _strict_integer(event["observed_count"], observed_type, dialect_name, maximum=100_000)
            if observed is None:
                return None
        tail_type = event["tail_type"]
        if tail_type == "null":
            tail = None
        else:
            expected_values = {"true": True, "false": False} if dialect_name == "postgresql" else {
                "1": True, "0": False,
            }
            if tail_type not in ({"true", "false"} if dialect_name == "sqlite" else {"boolean"}):
                return None
            tail = expected_values.get(event["tail_matches"])
            if tail is None:
                return None
        if tail is not None and type(tail) is not bool:
            return None
        if (code == "TAIL_MISMATCH" and tail is not False) \
                or (code == "OUTPUT_VALID" and tail is False) \
                or (code in {"COUNT_MISMATCH", "COUNT_UNKNOWN", "STRUCTURE_INVALID", "OUTPUT_EMPTY"}
                    and tail is not None) \
                or (code == "COUNT_UNKNOWN" and observed is not None) \
                or (code == "OUTPUT_EMPTY" and observed != 0):
            return None
        # The producer records a validation failure's code as its stop reason.
        # A successful-validation marker cannot accompany a known nonpassing
        # result, even when every individual field is otherwise well-formed.
        if ((code in _NONPASSING_VALIDATION_CODES or stop_reason in _NONPASSING_VALIDATION_CODES)
                and stop_reason != code) \
                or (stop_reason == "SUCCESS_ARTIFACT_VERIFIED" and code != "OUTPUT_VALID"):
            return None
        clean_result = {"code": code, "observed_count": observed, "tail_matches": tail}
    elif result_type != "null":
        return None
    elif stop_reason == "SUCCESS_ARTIFACT_VERIFIED":
        # The producer emits this marker only after a concrete OUTPUT_VALID
        # collection result. A null result is valid for non-success escapes.
        return None
    return {
        "stop_reason": stop_reason,
        "budget_consumed_ms": elapsed,
        "max_pages": maximum, "pages_consumed": consumed,
        "collection_result": clean_result,
    }


def _terminal_discoveries(rows):
    eligible = {}
    for row in rows:
        params = row.get("params")
        if (row.get("kind") == "DISCOVER" and row.get("state") in _TERMINAL_STATES
                and type(row.get("attempt_count")) is int and row["attempt_count"] >= 1
                and isinstance(row.get("id"), str) and row["id"]
                and isinstance(params, dict) and isinstance(params.get("source_id"), str)
                and params["source_id"]):
            eligible[row["id"]] = row
    return eligible


def _budget_receipts(connection, rows):
    eligible = _terminal_discoveries(rows)
    if not eligible:
        return {}
    dialect_name = connection.dialect.name
    payload = m.audit.c.payload
    attempts = [and_(m.audit.c.entity_id == operation_id,
                     _json_type(payload, ("attempt_count",), dialect_name) == ("integer" if dialect_name == "sqlite" else "number"),
                     _json_number_text(payload, ("attempt_count",)) == str(operation["attempt_count"]))
                for operation_id, operation in eligible.items()]
    selected = select(
        m.audit.c.entity_id, m.audit.c.action,
        _json_text(payload, ("state",)).label("state"),
        _json_type(payload, ("state",), dialect_name).label("state_type"),
        _json_number_text(payload, ("attempt_count",)).label("attempt_count"),
        _json_type(payload, ("collection_budget",), dialect_name).label("budget_type"),
        _json_text(payload, ("collection_budget", "stop_reason")).label("stop_reason"),
        _json_type(payload, ("collection_budget", "stop_reason"), dialect_name).label("stop_type"),
        _json_number_text(payload, ("collection_budget", "budget_consumed_ms")).label("elapsed"),
        _json_type(payload, ("collection_budget", "budget_consumed_ms"), dialect_name).label("elapsed_type"),
        _json_number_text(payload, ("collection_budget", "max_pages")).label("max_pages"),
        _json_type(payload, ("collection_budget", "max_pages"), dialect_name).label("max_pages_type"),
        _json_number_text(payload, ("collection_budget", "pages_consumed")).label("pages_consumed"),
        _json_type(payload, ("collection_budget", "pages_consumed"), dialect_name).label("pages_consumed_type"),
        _json_type(payload, ("collection_budget", "collection_result"), dialect_name).label("result_type"),
        _json_text(payload, ("collection_budget", "collection_result", "code")).label("result_code"),
        _json_type(payload, ("collection_budget", "collection_result", "code"), dialect_name).label("result_code_type"),
        _json_number_text(payload, ("collection_budget", "collection_result", "observed_count")).label("observed_count"),
        _json_type(payload, ("collection_budget", "collection_result", "observed_count"), dialect_name).label("observed_type"),
        _json_number_text(payload, ("collection_budget", "collection_result", "tail_matches")).label("tail_matches"),
        _json_type(payload, ("collection_budget", "collection_result", "tail_matches"), dialect_name).label("tail_type"),
        func.row_number().over(
            partition_by=m.audit.c.entity_id,
            order_by=(m.audit.c.timestamp.desc(), m.audit.c.id.desc()),
        ).label("receipt_rank"),
    ).where(
        or_(*attempts),
        m.audit.c.action.in_(("OPERATION_ATTEMPT_FINISHED", "OPERATION_DEAD_LETTERED")),
    )
    ranked = selected.subquery()
    # Filter to exact current attempts before ranking, then read at most two
    # receipt rows per operation to detect duplicate current-attempt evidence.
    events = connection.execute(select(ranked).where(ranked.c.receipt_rank <= 2).order_by(
        ranked.c.entity_id, ranked.c.receipt_rank,
    )).mappings().all()
    by_operation = {}
    for event in events:
        by_operation.setdefault(event["entity_id"], []).append(event)
    receipts = {}
    for operation_id, operation in eligible.items():
        candidates = by_operation.get(operation_id, [])
        if not candidates:
            continue
        latest = candidates[0]
        expected_action = ("OPERATION_DEAD_LETTERED" if operation["state"] == "DEAD_LETTERED"
                           else "OPERATION_ATTEMPT_FINISHED")
        clean = _safe_budget_receipt(latest, operation=operation, dialect_name=dialect_name)
        if latest["action"] != expected_action or clean is None:
            continue
        if len(candidates) > 1:
            continue
        receipts[operation_id] = clean
    return receipts


def _assert_profile_exists(store, profile_id: str):
    with store.engine.connect() as connection:
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
    if profile_exists is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "OPERATION_PROFILE_NOT_FOUND"},
        )


def _read_profile_progress(store, profile_id: str, limit: int, *, operation_id: str | None = None,
                           profile_missing_code: str = "OPERATION_PROFILE_NOT_FOUND"):
    with store.engine.connect() as connection:
        profile_exists = connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
        if profile_exists is None:
            raise HTTPException(
                status_code=404,
                detail={"code": profile_missing_code},
            )

        statement = select(m.operations).where(operation_profile_scope(
            profile_id, dialect_name=store.engine.dialect.name))
        if operation_id is not None:
            statement = statement.where(m.operations.c.id == operation_id)
        rows = list(connection.execute(
            statement.order_by(m.operations.c.updated_at.desc(), m.operations.c.id.desc())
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
        budget_receipts = _budget_receipts(connection, rows)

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
        if browser_diagnostic_parent_hint(row, profile_id=profile_id):
            public["browser_diagnostic_available"] = True
        if row.get("id") in budget_receipts:
            public["collection_budget"] = budget_receipts[row["id"]]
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


_MAX_OPERATION_ID_LENGTH = 128


def _valid_operation_id(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= _MAX_OPERATION_ID_LENGTH
            and value.isprintable())


def _read_profile_operation(store, profile_id: str, operation_id: str):
    """Return exactly one profile-owned operation from the fixed public allowlist.

    Reuses the list read's profile scope predicate and ``_PUBLIC_FIELDS``
    allowlist. A missing profile, a foreign operation, an unknown operation and a
    malformed operation id all answer with the identical 404 body, so neither
    ownership nor profile existence is disclosed. The list route keeps its own
    legacy ``OPERATION_PROFILE_NOT_FOUND`` answer.
    """
    if not _valid_operation_id(operation_id):
        raise HTTPException(status_code=404, detail={"code": "OPERATION_NOT_FOUND"})
    payload = _read_profile_progress(
        store, profile_id, 1, operation_id=operation_id,
        profile_missing_code="OPERATION_NOT_FOUND")
    if not payload["operations"]:
        raise HTTPException(status_code=404, detail={"code": "OPERATION_NOT_FOUND"})
    return payload["operations"][0]


def create_operation_progress_router(store) -> APIRouter:
    """Create a bounded, read-only operations view owned by one profile."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/operations/progress")
    def operation_progress(profile_id: str, limit: int = Query(default=100, ge=1, le=200)):
        return _read_profile_progress(store, profile_id, limit)

    @router.get("/profiles/{profile_id}/operations/{operation_id}/progress")
    def operation_detail(profile_id: str, operation_id: str):
        return _read_profile_operation(store, profile_id, operation_id)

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
