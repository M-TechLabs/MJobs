"""Reviewed, profile/job-scoped resume workspace editing endpoints."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.documents.errors import PreparationError
from services.documents.resume_templates import list_resume_templates
from services.documents.resume_workspace import (
    ResumeWorkspaceError,
    list_resume_workspace_revisions,
    workspace_language_metadata,
)
from services.documents.resume_workspace_export import (
    read_reviewed_resume_workspace_export,
    render_reviewed_resume_workspace_export,
    save_reviewed_resume_workspace_export,
)
from services.documents.resume_workspace_preview import (
    build_resume_workspace_draft_preview,
)
from services.documents.tailor import target_fingerprint


class Section(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    section_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    visible: bool
    position: int = Field(ge=0, le=49)
    fact_ids: list[str] = Field(min_length=1, max_length=100)


class PreviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    template_id: str = Field(min_length=1, max_length=96)
    sections: list[Section] = Field(min_length=1, max_length=50)
    expected_profile_version: str = Field(min_length=1, max_length=128)
    expected_job_fingerprint: str = Field(min_length=1, max_length=128)
    expected_template_version: str = Field(min_length=1, max_length=64)
    expected_workspace_version: int | None = Field(default=None, ge=1)
    source_language: str | None = None
    document_language: str | None = None

    @model_validator(mode="after")
    def layout(self):
        ids = [s.section_id for s in self.sections]
        positions = [s.position for s in self.sections]
        if len(ids) != len(set(ids)) or sorted(positions) != list(range(len(positions))) or not any(s.visible for s in self.sections):
            raise ValueError("invalid resume workspace layout")
        return self


class SaveInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_version: int | None
    profile_version: str = Field(min_length=1, max_length=128)
    job_fingerprint: str = Field(min_length=1, max_length=128)
    template_id: str = Field(min_length=1, max_length=96)
    sections: list[Section] = Field(min_length=1, max_length=50)
    preview_fingerprint: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    reviewed: bool
    request_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    source_language: str | None = None
    document_language: str | None = None

    @model_validator(mode="after")
    def layout(self):
        ids = [s.section_id for s in self.sections]
        positions = [s.position for s in self.sections]
        if len(ids) != len(set(ids)) or sorted(positions) != list(range(len(positions))) or not any(s.visible for s in self.sections):
            raise ValueError("invalid resume workspace layout")
        return self


_PUBLIC_ERROR_STATUSES = {
    "AVOID_LIST_BLOCKED": 409,
    "DOCUMENT_CONTENT_MISMATCH": 500,
    "DOCUMENT_FONT_UNAVAILABLE": 500,
    "DOCUMENT_UNSUPPORTED_GLYPH": 500,
    "RESUME_TEMPLATE_SELECTION_INVALID": 500,
    "RESUME_TEMPLATE_VERSION_REQUIRED": 500,
    "RESUME_TEMPLATE_VERSION_STALE": 409,
    "RESUME_WORKSPACE_INVALID": 422,
    "RESUME_WORKSPACE_JOB_STALE": 409,
    "RESUME_WORKSPACE_NOT_FOUND": 404,
    "RESUME_WORKSPACE_EXPORT_TIMEOUT": 504,
    "RESUME_WORKSPACE_PREVIEW_INVALID": 500,
    "RESUME_WORKSPACE_PREVIEW_STALE": 409,
    "RESUME_WORKSPACE_PROFILE_STALE": 409,
    "RESUME_WORKSPACE_REQUEST_CONFLICT": 409,
    "RESUME_WORKSPACE_REVIEW_REQUIRED": 422,
    "RESUME_WORKSPACE_SERVICE_ERROR": 500,
    "RESUME_WORKSPACE_STALE_CONTEXT": 409,
    "RESUME_WORKSPACE_STALE_VERSION": 409,
}


def _public_error_code(error: Exception) -> str:
    """Retain known domain codes; dependency diagnostics are private."""
    if isinstance(error, (ResumeWorkspaceError, PreparationError)):
        code = getattr(error, "code", None)
        if type(code) is str and code in _PUBLIC_ERROR_STATUSES:
            return code
    return "RESUME_WORKSPACE_SERVICE_ERROR"


def _raise(error: Exception, *, invalid_not_found: bool = False):
    code = _public_error_code(error)
    if invalid_not_found and code == "RESUME_WORKSPACE_INVALID":
        code = "RESUME_WORKSPACE_NOT_FOUND"
    raise HTTPException(_PUBLIC_ERROR_STATUSES[code], {"code": code}) from None


def _json_row(row):
    value = dict(row)
    if isinstance(value.get("created_at"), datetime):
        value["created_at"] = value["created_at"].isoformat()
    return value


def create_resume_workspace_editor_router(store):
    router = APIRouter()

    def workspace_export_language_headers(
        profile_id: str, job_id: str, version: int,
    ) -> dict[str, str]:
        rows = list_resume_workspace_revisions(store, profile_id, job_id)
        revision = next(
            (row for row in rows if row.get("version") == version), None,
        )
        language = workspace_language_metadata(
            revision.get("source_refs") if revision is not None else None,
        ).get("document_language")
        return {"Content-Language": language} if language else {}

    @router.get("/resume-workspace/templates")
    def templates():
        return {"templates": list_resume_templates()}

    @router.get("/profiles/{profile_id}/jobs/{job_id}/resume-workspace")
    def read(profile_id: str, job_id: str):
        try:
            versions = [_json_row(row) for row in list_resume_workspace_revisions(store, profile_id, job_id)]
        except Exception as error:
            _raise(error, invalid_not_found=True)
        return {"profile_id": profile_id, "job_id": job_id,
                "current": versions[-1] if versions else None, "versions": versions}

    @router.post("/profiles/{profile_id}/jobs/{job_id}/resume-workspace/preview")
    def preview(profile_id: str, job_id: str, value: PreviewInput):
        def current_base_revision():
            try:
                revisions = list_resume_workspace_revisions(store, profile_id, job_id)
            except Exception as error:
                _raise(error, invalid_not_found=True)
            revision = revisions[-1] if revisions else None
            if (revision is None or revision.get("version") != value.expected_workspace_version):
                raise ResumeWorkspaceError(
                    "RESUME_WORKSPACE_STALE_VERSION",
                    "The workspace changed since this preview was requested.",
                )
            if revision.get("profile_id") != profile_id or revision.get("job_id") != job_id:
                raise ResumeWorkspaceError(
                    "RESUME_WORKSPACE_STALE_CONTEXT",
                    "The workspace belongs to a different profile or job.",
                )
            return revision

        def current_target_snapshot():
            try:
                profile = store.profile(profile_id)
                job = store.job(job_id, profile_id)
            except Exception:
                raise ResumeWorkspaceError(
                    "RESUME_WORKSPACE_STALE_CONTEXT",
                    "The requested profile/job workspace is unavailable.",
                ) from None
            if (not isinstance(profile, dict) or type(profile.get("version")) is not str
                    or profile["version"] != value.expected_profile_version):
                raise ResumeWorkspaceError(
                    "RESUME_WORKSPACE_PROFILE_STALE",
                    "The profile changed; reload the current approved facts before previewing.",
                )
            try:
                fingerprint = target_fingerprint(job)
            except (KeyError, TypeError, ValueError):
                fingerprint = None
            if fingerprint != value.expected_job_fingerprint:
                raise ResumeWorkspaceError(
                    "RESUME_WORKSPACE_JOB_STALE",
                    "The job changed; reload the saved job before previewing.",
                )
            return profile, job

        try:
            base_revision = (current_base_revision()
                             if value.expected_workspace_version is not None else None)
            result = build_resume_workspace_draft_preview(
                store, profile_id, job_id,
                template_id=value.template_id,
                sections=[item.model_dump() for item in value.sections],
                expected_profile_version=value.expected_profile_version,
                expected_job_fingerprint=value.expected_job_fingerprint,
                expected_template_version=value.expected_template_version,
                source_language=value.source_language,
                document_language=value.document_language,
            )
            if base_revision is not None:
                current_target_snapshot()
                latest_revision = current_base_revision()
                exact_revision = (
                    "id", "version", "profile_id", "job_id", "profile_version",
                    "job_fingerprint", "template_id", "sections", "preview_fingerprint",
                    "rendered_text", "source_refs", "request_id", "payload_fingerprint",
                    "created_at",
                )
                if any(base_revision.get(key) != latest_revision.get(key)
                       for key in exact_revision):
                    raise ResumeWorkspaceError(
                        "RESUME_WORKSPACE_STALE_VERSION",
                        "The workspace changed while this preview was rendered.",
                    )
                result = {**result, "base_workspace_version": value.expected_workspace_version}
        except HTTPException:
            raise
        except Exception as error:
            _raise(error)
        return result

    @router.put("/profiles/{profile_id}/jobs/{job_id}/resume-workspace")
    def save(profile_id: str, job_id: str, value: SaveInput):
        try:
            row = save_reviewed_resume_workspace_export(
                store, profile_id=profile_id, job_id=job_id,
                expected_version=value.expected_version,
                profile_version=value.profile_version,
                job_fingerprint=value.job_fingerprint,
                template_id=value.template_id,
                sections=[item.model_dump() for item in value.sections],
                preview_fingerprint=value.preview_fingerprint,
                reviewed=value.reviewed, request_id=value.request_id,
                source_language=value.source_language,
                document_language=value.document_language,
            )
        except Exception as error:
            _raise(error)
        replayed = row.pop("replayed", False)
        return {"workspace_revision": _json_row(row), "replayed": replayed}

    @router.get("/profiles/{profile_id}/jobs/{job_id}/resume-workspace/versions/{version}/text")
    def export(profile_id: str, job_id: str, version: int):
        try:
            text = read_reviewed_resume_workspace_export(store, profile_id, job_id, version)
        except Exception as error:
            _raise(error, invalid_not_found=True)
        return PlainTextResponse(text, headers={
            "Content-Disposition": f'attachment; filename="resume-workspace-v{version}.txt"',
            **workspace_export_language_headers(profile_id, job_id, version),
        })

    @router.get("/profiles/{profile_id}/jobs/{job_id}/resume-workspace/versions/{version}/{format}")
    def export_format(profile_id: str, job_id: str, version: int, format: str):
        if format not in {"docx", "pdf", "txt"}:
            raise HTTPException(404, {"code": "RESUME_WORKSPACE_EXPORT_NOT_FOUND"})
        try:
            content = render_reviewed_resume_workspace_export(store, profile_id, job_id, version, format)
        except Exception as error:
            _raise(error)
        media_type = {
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "pdf": "application/pdf",
            "txt": "text/plain; charset=utf-8",
        }[format]
        return Response(content, media_type=media_type,
                        headers={
                            "Content-Disposition": f'attachment; filename="resume-workspace-v{version}.{format}"',
                            **workspace_export_language_headers(profile_id, job_id, version),
                        })

    return router
