"""Profile-scoped API for append-only Google Sheets tracker preview and sync."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from services.sheets_tracker_sync import (
    SheetsTrackerSyncError,
    execute_sheets_tracker_sync,
    plan_sheets_tracker_sync,
    read_sheets_tracker_target,
    save_sheets_tracker_target,
)


_MAX_SMALL_BODY_BYTES = 16_384
_MAX_SNAPSHOT_BODY_BYTES = 1_048_576

_ERROR_CODES = {
    "PROFILE_NOT_FOUND": (404, "SHEETS_TRACKER_PROFILE_NOT_FOUND"),
    "INVALID_TARGET": (422, "SHEETS_TRACKER_INVALID_TARGET"),
    "TARGET_DISABLED": (409, "SHEETS_TRACKER_TARGET_DISABLED"),
    "CONFIRMATION_REQUIRED": (422, "SHEETS_TRACKER_CONFIRMATION_REQUIRED"),
    "PLAN_REQUIRED": (422, "SHEETS_TRACKER_PLAN_REQUIRED"),
    "PLAN_STALE": (409, "SHEETS_TRACKER_PLAN_STALE"),
    "SYNC_BUSY": (503, "SHEETS_TRACKER_SYNC_BUSY"),
    "SYNC_COMMIT_FAILED": (503, "SHEETS_TRACKER_SYNC_FAILED"),
    "TRANSPORT_UNAVAILABLE": (503, "SHEETS_TRACKER_TRANSPORT_UNAVAILABLE"),
    "TRANSPORT_NOT_APPEND_ONLY": (503, "SHEETS_TRACKER_TRANSPORT_UNAVAILABLE"),
    "TRANSPORT_SNAPSHOT_INVALID": (502, "SHEETS_TRACKER_TRANSPORT_FAILED"),
    "TRANSPORT_READ_FAILED": (502, "SHEETS_TRACKER_TRANSPORT_FAILED"),
    "TRANSPORT_APPEND_FAILED": (502, "SHEETS_TRACKER_APPEND_FAILED"),
    "TRANSPORT_APPEND_UNCONFIRMED": (502, "SHEETS_TRACKER_APPEND_UNCONFIRMED"),
}


def _json_response(payload, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        payload,
        status_code=status_code,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _http_error(error: SheetsTrackerSyncError) -> HTTPException:
    if error.code in _ERROR_CODES:
        status_code, code = _ERROR_CODES[error.code]
    elif error.code.startswith("PREVIEW_"):
        if error.code == "PREVIEW_TOO_LARGE":
            status_code, code = 413, "SHEETS_TRACKER_PREVIEW_TOO_LARGE"
        else:
            status_code, code = 422, error.code
    else:
        status_code, code = 422, "SHEETS_TRACKER_INVALID_REQUEST"
    return HTTPException(status_code=status_code, detail={"code": code})


def _check_profile_header(request: Request, profile_id: str) -> None:
    selected_profile_id = request.headers.get("X-Profile-ID")
    if selected_profile_id is not None and selected_profile_id != profile_id:
        raise HTTPException(
            status_code=404,
            detail={"code": "SHEETS_TRACKER_PROFILE_NOT_FOUND"},
        )


async def _read_json_object(
    request: Request,
    *,
    max_bytes: int,
    object_code: str,
) -> dict:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail={"code": "SHEETS_TRACKER_JSON_REQUIRED"})
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            raise HTTPException(
                status_code=400, detail={"code": "SHEETS_TRACKER_INVALID_BODY"},
            ) from None
        if declared_size < 0:
            raise HTTPException(status_code=400, detail={"code": "SHEETS_TRACKER_INVALID_BODY"})
        if declared_size > max_bytes:
            raise HTTPException(status_code=413, detail={"code": "SHEETS_TRACKER_BODY_TOO_LARGE"})
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise HTTPException(status_code=413, detail={"code": "SHEETS_TRACKER_BODY_TOO_LARGE"})
        body.extend(chunk)
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(
            status_code=400, detail={"code": "SHEETS_TRACKER_INVALID_BODY"},
        ) from None
    if not isinstance(value, dict):
        raise HTTPException(status_code=422, detail={"code": object_code})
    return value


def create_sheets_tracker_router(store, *, transport=None) -> APIRouter:
    """Create offline-capable plan routes and explicit append-only sync routes.

    The default has no transport, so sync fails closed with a fixed unavailable
    error and no network I/O. Tests or a future local adapter may inject an
    object explicitly marked ``append_only = True`` with only ``read_snapshot``
    and ``append_rows`` used by the service.
    """
    router = APIRouter()

    @router.get("/profiles/{profile_id}/sheets-tracker/target")
    async def read_target(profile_id: str, request: Request):
        _check_profile_header(request, profile_id)
        try:
            result = await run_in_threadpool(
                read_sheets_tracker_target, store, profile_id,
            )
        except SheetsTrackerSyncError as error:
            raise _http_error(error) from None
        except Exception:
            raise HTTPException(status_code=500, detail={"code": "SHEETS_TRACKER_FAILED"}) from None
        return _json_response(result)

    @router.put("/profiles/{profile_id}/sheets-tracker/target")
    async def save_target(profile_id: str, request: Request):
        _check_profile_header(request, profile_id)
        body = await _read_json_object(
            request,
            max_bytes=_MAX_SMALL_BODY_BYTES,
            object_code="SHEETS_TRACKER_INVALID_TARGET",
        )
        if set(body) != {"enabled", "spreadsheet_id", "sheet_name"}:
            raise HTTPException(
                status_code=422, detail={"code": "SHEETS_TRACKER_INVALID_TARGET"},
            )
        try:
            result = await run_in_threadpool(
                save_sheets_tracker_target, store, profile_id, body,
            )
        except SheetsTrackerSyncError as error:
            raise _http_error(error) from None
        except Exception:
            raise HTTPException(status_code=500, detail={"code": "SHEETS_TRACKER_FAILED"}) from None
        return _json_response(result)

    @router.post("/profiles/{profile_id}/sheets-tracker/plan")
    async def preview_plan(profile_id: str, request: Request):
        _check_profile_header(request, profile_id)
        body = await _read_json_object(
            request,
            max_bytes=_MAX_SNAPSHOT_BODY_BYTES,
            object_code="SHEETS_TRACKER_INVALID_SNAPSHOT",
        )
        if set(body) != {"headers", "rows"}:
            raise HTTPException(
                status_code=422, detail={"code": "SHEETS_TRACKER_INVALID_SNAPSHOT"},
            )
        try:
            result = await run_in_threadpool(
                plan_sheets_tracker_sync, store, profile_id,
                body["headers"], body["rows"],
            )
        except SheetsTrackerSyncError as error:
            raise _http_error(error) from None
        except Exception:
            raise HTTPException(status_code=500, detail={"code": "SHEETS_TRACKER_FAILED"}) from None
        return _json_response(result)

    @router.post("/profiles/{profile_id}/sheets-tracker/sync")
    async def confirm_sync(profile_id: str, request: Request):
        _check_profile_header(request, profile_id)
        body = await _read_json_object(
            request,
            max_bytes=_MAX_SMALL_BODY_BYTES,
            object_code="SHEETS_TRACKER_INVALID_REQUEST",
        )
        if set(body) != {"confirmed", "expected_plan_sha256"}:
            raise HTTPException(
                status_code=422, detail={"code": "SHEETS_TRACKER_INVALID_REQUEST"},
            )
        if body["confirmed"] is not True:
            raise HTTPException(
                status_code=422, detail={"code": "SHEETS_TRACKER_CONFIRMATION_REQUIRED"},
            )
        try:
            result = await run_in_threadpool(
                execute_sheets_tracker_sync,
                store,
                profile_id,
                transport,
                confirmed=body["confirmed"],
                expected_plan_sha256=body["expected_plan_sha256"],
            )
        except SheetsTrackerSyncError as error:
            raise _http_error(error) from None
        except Exception:
            raise HTTPException(status_code=500, detail={"code": "SHEETS_TRACKER_FAILED"}) from None
        return _json_response(result)

    return router
