"""Profile-scoped local LinkedIn export import and CareerFact review routes."""
from __future__ import annotations

from typing import Literal
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import NoResultFound
from starlette.concurrency import run_in_threadpool

from services.career_profile.linkedin_export import (
    MAX_IMPORT_BYTES, LinkedInExportError, import_linkedin_export,
    list_linkedin_imports, read_linkedin_import, review_linkedin_claim,
)
from services.documents.uploads import UploadIntegrityError


class LinkedInClaimReviewInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    decision: Literal["APPROVE", "REJECT", "EDIT"]
    expected_text_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    edited_text: str | None = Field(default=None, min_length=1, max_length=4000)
    confirm_retry: bool = False
    decision_token: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_current_profile_version: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def _invoke(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except LinkedInExportError as error:
        raise HTTPException(error.status_code, detail={"code": error.code}) from None
    except UploadIntegrityError as error:
        raise HTTPException(409, detail={"code": "IMPORT_STORAGE_INTEGRITY"}) from None
    except NoResultFound:
        raise HTTPException(404, detail={"code": "PROFILE_NOT_FOUND"}) from None


def create_linkedin_profile_import_router(store, output_dir) -> APIRouter:
    router = APIRouter()

    @router.get("/profiles/{profile_id}/linkedin-exports")
    def list_imports(profile_id: str):
        return _invoke(lambda: {"profile_id": profile_id,
                               "imports": list_linkedin_imports(store, profile_id)})

    @router.post("/profiles/{profile_id}/linkedin-exports", status_code=201)
    async def import_export(profile_id: str, request: Request):
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in {"application/zip", "application/x-zip-compressed"}:
            raise HTTPException(415, detail={"code": "IMPORT_MEDIA_TYPE_UNSUPPORTED"})
        content_length = request.headers.get("content-length")
        if content_length is not None and (not content_length.isdecimal() or int(content_length) > MAX_IMPORT_BYTES):
            raise HTTPException(413, detail={"code": "IMPORT_TOO_LARGE_OR_EMPTY"})
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_IMPORT_BYTES:
                raise HTTPException(413, detail={"code": "IMPORT_TOO_LARGE_OR_EMPTY"})
            body.extend(chunk)
        filename = unquote(request.headers.get("x-filename", ""))
        try:
            result = await run_in_threadpool(import_linkedin_export, store, output_dir,
                                             profile_id, filename, bytes(body))
        except LinkedInExportError as error:
            raise HTTPException(error.status_code, detail={"code": error.code}) from None
        except UploadIntegrityError:
            raise HTTPException(409, detail={"code": "IMPORT_STORAGE_INTEGRITY"}) from None
        except NoResultFound:
            raise HTTPException(404, detail={"code": "PROFILE_NOT_FOUND"}) from None
        return result

    @router.get("/profiles/{profile_id}/linkedin-exports/{import_id}")
    def get_import(profile_id: str, import_id: str):
        return _invoke(read_linkedin_import, store, output_dir, profile_id, import_id)

    @router.post("/profiles/{profile_id}/linkedin-exports/{import_id}/claims/{claim_id}/review")
    def review_claim(profile_id: str, import_id: str, claim_id: str, value: LinkedInClaimReviewInput):
        return _invoke(review_linkedin_claim, store, profile_id, import_id, claim_id,
                       decision=value.decision,
                       expected_sha256=value.expected_text_sha256,
                       edited_text=value.edited_text,
                       confirm_retry=value.confirm_retry,
                       retry_decision_token=value.decision_token,
                       expected_current_profile_version=value.expected_current_profile_version)

    return router
