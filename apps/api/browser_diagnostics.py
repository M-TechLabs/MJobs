"""Profile-scoped admission and read API for bounded BrowserCollection diagnostics."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from services.discovery.browser_diagnostic import (
    BrowserDiagnosticError,
    list_parent_browser_diagnostics,
    queue_browser_collection_diagnostic,
    read_browser_diagnostic_result,
)
from services.discovery.sources.registry import (
    DEFAULT_SOURCE_ADAPTER_REGISTRY,
    SourceAdapterRegistry,
)


class BrowserDiagnosticRerunInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    max_pages: int | None = Field(default=None, strict=True, ge=1, le=100)
    attempt: int | None = Field(default=None, strict=True, ge=1)


def create_browser_diagnostics_router(
    store,
    *,
    source_registry: SourceAdapterRegistry = DEFAULT_SOURCE_ADAPTER_REGISTRY,
) -> APIRouter:
    router = APIRouter()

    @router.post(
        "/profiles/{profile_id}/collections/{parent_operation_id}/diagnostic-reruns",
        status_code=202,
    )
    def request_diagnostic_rerun(
        profile_id: str,
        parent_operation_id: str,
        value: BrowserDiagnosticRerunInput | None = None,
    ):
        payload = value or BrowserDiagnosticRerunInput()
        try:
            return queue_browser_collection_diagnostic(
                store,
                profile_id=profile_id,
                parent_operation_id=parent_operation_id,
                request_id=payload.request_id,
                max_pages=payload.max_pages,
                attempt=payload.attempt,
                source_registry=source_registry,
            )
        except BrowserDiagnosticError as exc:
            raise HTTPException(exc.status_code, {"code": exc.code}) from None

    @router.get(
        "/profiles/{profile_id}/collections/{parent_operation_id}/diagnostic-reruns",
    )
    def list_diagnostic_reruns(profile_id: str, parent_operation_id: str):
        try:
            return list_parent_browser_diagnostics(
                store,
                profile_id=profile_id,
                parent_operation_id=parent_operation_id,
            )
        except BrowserDiagnosticError as exc:
            raise HTTPException(exc.status_code, {"code": exc.code}) from None

    @router.get(
        "/profiles/{profile_id}/diagnostic-reruns/{diagnostic_operation_id}",
    )
    def get_diagnostic_rerun(profile_id: str, diagnostic_operation_id: str):
        try:
            return read_browser_diagnostic_result(
                store,
                profile_id=profile_id,
                diagnostic_operation_id=diagnostic_operation_id,
            )
        except BrowserDiagnosticError as exc:
            raise HTTPException(exc.status_code, {"code": exc.code}) from None

    return router
