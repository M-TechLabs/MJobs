"""Profile-scoped downloadable data exports."""
from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import NoResultFound
from starlette.concurrency import run_in_threadpool


_FILENAMES = {
    "jobs": "mjobs-jobs.csv",
    "applications": "mjobs-applications.csv",
    "profile": "mjobs-profile.json",
    "backup": "mjobs-profile-backup.json",
    "source_metadata": "mjobs-source-metadata.json",
}
_MAX_PREVIEW_BODY_BYTES = 1_048_576


def _profile_exists(store, profile_id: str) -> None:
    try:
        store.profile(profile_id)
    except NoResultFound:
        raise HTTPException(
            status_code=404,
            detail={"code": "DATA_EXPORT_PROFILE_NOT_FOUND"},
        ) from None
    except Exception:
        raise HTTPException(
            status_code=500,
            detail={"code": "DATA_EXPORT_FAILED"},
        ) from None


def _service_functions():
    # Resolve lazily so the API module remains importable during service startup
    # and the service can be developed independently from the router.
    from services.data_export import (
        export_applications_csv,
        export_jobs_csv,
        export_profile_backup,
        export_profile_json,
        export_source_metadata_json,
        preview_sheets_tracker,
    )
    return {
        "jobs": export_jobs_csv,
        "applications": export_applications_csv,
        "profile": export_profile_json,
        "backup": export_profile_backup,
        "source_metadata": export_source_metadata_json,
        "sheets_preview": preview_sheets_tracker,
    }


async def _preview_snapshot_body(request: Request) -> dict:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().casefold()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail={"code": "SHEETS_PREVIEW_JSON_REQUIRED"})
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError:
            raise HTTPException(status_code=400, detail={"code": "SHEETS_PREVIEW_INVALID_BODY"}) from None
        if declared_size < 0:
            raise HTTPException(status_code=400, detail={"code": "SHEETS_PREVIEW_INVALID_BODY"})
        if declared_size > _MAX_PREVIEW_BODY_BYTES:
            raise HTTPException(status_code=413, detail={"code": "SHEETS_PREVIEW_TOO_LARGE"})

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_PREVIEW_BODY_BYTES:
            raise HTTPException(status_code=413, detail={"code": "SHEETS_PREVIEW_TOO_LARGE"})
        body.extend(chunk)
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise HTTPException(status_code=400, detail={"code": "SHEETS_PREVIEW_INVALID_BODY"}) from None
    if not isinstance(value, dict) or set(value) != {"headers", "rows"}:
        raise HTTPException(status_code=422, detail={"code": "SHEETS_PREVIEW_INVALID_SNAPSHOT"})
    return value


def _attachment(content: str, kind: str, media_type: str) -> Response:
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{_FILENAMES[kind]}"'},
    )


def _json_document(value, profile_id: str, kind: str) -> str:
    try:
        parsed = json.loads(value) if kind == "profile" and isinstance(value, str) else value
        if not isinstance(parsed, dict):
            raise ValueError
        profile = parsed.get("profile")
        if (parsed.get("profile_id") != profile_id
                or not isinstance(profile, dict)
                or profile.get("id") != profile_id):
            raise ValueError
        return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError, UnicodeError):
        raise HTTPException(
            status_code=500,
            detail={"code": "DATA_EXPORT_RESPONSE_INVALID"},
        ) from None


def create_data_export_router(store, *, output_dir=None) -> APIRouter:
    """Create profile-authenticated CSV, JSON, and complete-backup downloads."""
    router = APIRouter()

    def export_text(profile_id: str, kind: str):
        _profile_exists(store, profile_id)
        try:
            content = _service_functions()[kind](store, profile_id)
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "DATA_EXPORT_PROFILE_NOT_FOUND"},
            ) from None
        except HTTPException:
            raise
        except Exception as error:
            from services.data_export import DataExportError
            if (isinstance(error, DataExportError)
                    and error.code == "EXPORT_TIMEOUT"):
                raise HTTPException(
                    status_code=504,
                    detail={"code": "DATA_EXPORT_TIMEOUT"},
                ) from None
            raise HTTPException(
                status_code=500,
                detail={"code": "DATA_EXPORT_FAILED"},
            ) from None
        if not isinstance(content, str):
            raise HTTPException(
                status_code=500,
                detail={"code": "DATA_EXPORT_RESPONSE_INVALID"},
            )
        if kind in {"jobs", "applications"}:
            return _attachment(content, kind, "text/csv; charset=utf-8")
        normalized = _json_document(content, profile_id, kind)
        return _attachment(normalized, kind, "application/json")

    @router.get("/profiles/{profile_id}/exports/jobs.csv")
    def export_jobs(profile_id: str):
        return export_text(profile_id, "jobs")

    @router.get("/profiles/{profile_id}/exports/applications.csv")
    def export_applications(profile_id: str):
        return export_text(profile_id, "applications")

    @router.get("/profiles/{profile_id}/exports/profile.json")
    def export_profile(profile_id: str):
        return export_text(profile_id, "profile")

    @router.get("/profiles/{profile_id}/exports/backup.json")
    def export_backup(profile_id: str):
        _profile_exists(store, profile_id)
        try:
            content = _service_functions()["backup"](
                store, profile_id, output_dir=output_dir,
            )
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "DATA_EXPORT_PROFILE_NOT_FOUND"},
            ) from None
        except HTTPException:
            raise
        except Exception as error:
            from services.data_export import DataExportError
            if (isinstance(error, DataExportError)
                    and error.code == "EXPORT_TIMEOUT"):
                raise HTTPException(
                    status_code=504,
                    detail={"code": "DATA_EXPORT_TIMEOUT"},
                ) from None
            raise HTTPException(
                status_code=500,
                detail={"code": "DATA_EXPORT_FAILED"},
            ) from None
        normalized = _json_document(content, profile_id, "backup")
        return _attachment(normalized, "backup", "application/json")

    @router.get("/profiles/{profile_id}/exports/source-metadata.json")
    def export_source_metadata(profile_id: str):
        from services.data_export import DataExportError

        _profile_exists(store, profile_id)
        try:
            content = _service_functions()["source_metadata"](store, profile_id)
        except (NoResultFound, DataExportError) as error:
            if isinstance(error, NoResultFound) or getattr(error, "code", None) == "PROFILE_NOT_FOUND":
                status_code, code = 404, "DATA_EXPORT_PROFILE_NOT_FOUND"
            elif getattr(error, "code", None) == "EXPORT_TOO_LARGE":
                status_code, code = 413, "DATA_EXPORT_TOO_LARGE"
            else:
                status_code, code = 500, "DATA_EXPORT_FAILED"
            raise HTTPException(status_code=status_code, detail={"code": code}) from None
        except Exception:
            raise HTTPException(status_code=500, detail={"code": "DATA_EXPORT_FAILED"}) from None
        try:
            parsed = json.loads(content)
            if (not isinstance(parsed, dict) or parsed.get("profile_id") != profile_id
                    or type(parsed.get("schema_version")) is not int
                    or parsed.get("schema_version") != 1
                    or parsed.get("export_type") != "source_metadata"
                    or not isinstance(parsed.get("postings"), list)):
                raise ValueError
        except (TypeError, ValueError, UnicodeError):
            raise HTTPException(
                status_code=500, detail={"code": "DATA_EXPORT_RESPONSE_INVALID"},
            ) from None
        response = _attachment(content, "source_metadata", "application/json")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @router.post("/profiles/{profile_id}/exports/sheets/preview")
    async def preview_sheets_tracker(profile_id: str, request: Request):
        # Match the profile-path gate used by other API actions: anonymous local
        # clients may use the explicit path, but a stale selected-profile header
        # cannot redirect or cross the requested profile boundary.
        selected_profile_id = request.headers.get("X-Profile-ID")
        if selected_profile_id is not None and selected_profile_id != profile_id:
            raise HTTPException(
                status_code=404,
                detail={"code": "DATA_EXPORT_PROFILE_NOT_FOUND"},
            )
        # Profile lookup and the preview use synchronous SQLAlchemy and CPU-bound matching,
        # so both run off the event loop. The preview opens and closes its own connection
        # inside that single worker call; no session or connection crosses threads.
        await run_in_threadpool(_profile_exists, store, profile_id)
        snapshot = await _preview_snapshot_body(request)
        from services.data_export import DataExportError
        from services.sheets_tracker_preview import SheetsTrackerPreviewError

        try:
            result = await run_in_threadpool(
                _service_functions()["sheets_preview"],
                store, profile_id, snapshot["headers"], snapshot["rows"],
            )
        except NoResultFound:
            raise HTTPException(
                status_code=404,
                detail={"code": "DATA_EXPORT_PROFILE_NOT_FOUND"},
            ) from None
        except DataExportError as error:
            status_code = 404 if error.code == "PROFILE_NOT_FOUND" else (
                413 if error.code == "EXPORT_TOO_LARGE" else 500
            )
            code = "DATA_EXPORT_PROFILE_NOT_FOUND" if status_code == 404 else (
                "SHEETS_PREVIEW_TOO_LARGE" if status_code == 413 else "DATA_EXPORT_FAILED"
            )
            raise HTTPException(status_code=status_code, detail={"code": code}) from None
        except SheetsTrackerPreviewError as error:
            status_code = 413 if error.code == "PREVIEW_TOO_LARGE" else 422
            code = "SHEETS_PREVIEW_TOO_LARGE" if status_code == 413 else error.code
            raise HTTPException(status_code=status_code, detail={"code": code}) from None
        except Exception:
            raise HTTPException(status_code=500, detail={"code": "DATA_EXPORT_FAILED"}) from None
        return JSONResponse(
            result,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    return router
