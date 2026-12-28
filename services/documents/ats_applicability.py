"""Trusted employer/tenant ATS applicability for a profile-owned application.

Resolution consumes only persisted application, job, company, route and ATS
tenant evidence through the existing route-authority contract. Request data,
raw detector dictionaries and profile declarations never establish employer or
tenant applicability. When trusted evidence is absent or ambiguous the result
stays UNKNOWN so provider-scoped compatibility rules remain UNKNOWN.
"""
from __future__ import annotations

import hashlib

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from packages.persistence import models as m
from services.dedupe.routes import qualify_route_authority
from services.documents.ats_resume_compatibility import (
    TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE,
    _PROVIDERS,
)


MAX_APPLICATION_ID_CHARS = 128


class AtsApplicabilityError(ValueError):
    """Sanitized service error for trusted applicability lookup failures."""

    def __init__(self, code: str, message: str, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _valid_text(value: object, *, max_chars: int) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= max_chars
        and value.strip() == value
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _unknown_resolution(application_id: str, *, basis: str, route_id: str | None = None) -> dict:
    return {
        "status": "UNKNOWN",
        "basis": basis,
        "application_id": application_id,
        "route_id": route_id,
        "provider": None,
        "tenant_sha256": None,
    }


def resolve_application_employer_tenant_applicability(
    store,
    owner_profile_id: str,
    application_id: object,
) -> dict:
    """Resolve one profile-owned application's persisted employer/tenant ATS.

    Returns a sanitized resolution with status VERIFIED only when the
    application's exact persisted route currently qualifies as VERIFIED_ATS
    through the existing route-authority resolver and names a supported
    compatibility provider. Tenant text is never echoed; a SHA-256 binding is
    returned instead. Missing, foreign-profile, mismatched or unsupported
    application data fails closed without mutating any record.
    """
    if not _valid_text(application_id, max_chars=MAX_APPLICATION_ID_CHARS):
        raise AtsApplicabilityError(
            "ATS_COMPATIBILITY_APPLICATION_INVALID",
            "Select a valid application",
        )
    try:
        with store.engine.connect() as connection:
            application_row = connection.execute(
                select(m.applications).where(m.applications.c.id == application_id)
            ).mappings().one_or_none()
            if application_row is None or application_row["profile_id"] != owner_profile_id:
                raise AtsApplicabilityError(
                    "ATS_COMPATIBILITY_APPLICATION_NOT_FOUND",
                    "Application was not found for this profile",
                    404,
                )
            application = dict(application_row)
            route_id = application.get("route_id")
            if not _valid_text(route_id, max_chars=128):
                return _unknown_resolution(
                    application_id,
                    basis="NO_APPLICATION_ROUTE",
                )
            route_row = connection.execute(
                select(m.routes).where(m.routes.c.id == route_id)
            ).mappings().one_or_none()
            if route_row is None or route_row["job_id"] != application.get("job_id"):
                return _unknown_resolution(
                    application_id,
                    basis="NO_APPLICATION_ROUTE",
                )
            route_record = dict(route_row)
            try:
                qualified = qualify_route_authority(connection, [route_record])[0]
            except (KeyError, TypeError, ValueError):
                qualified = {**route_record, "authority": "UNKNOWN"}
    except AtsApplicabilityError:
        raise
    except SQLAlchemyError:
        raise AtsApplicabilityError(
            "ATS_COMPATIBILITY_STORAGE_UNAVAILABLE",
            "Compatibility profile storage is unavailable",
            503,
        ) from None

    if qualified.get("authority") != "VERIFIED_ATS":
        return _unknown_resolution(
            application_id,
            basis="UNVERIFIED_APPLICATION_ROUTE",
            route_id=route_id,
        )
    provider = qualified.get("provider")
    tenant = qualified.get("tenant")
    if type(provider) is not str or provider not in _PROVIDERS:
        return _unknown_resolution(
            application_id,
            basis="UNSUPPORTED_PROVIDER_ROUTE",
            route_id=route_id,
        )
    if (type(tenant) is not str or not tenant or len(tenant) > 256
            or any(ord(character) < 32 or ord(character) == 127 for character in tenant)):
        return _unknown_resolution(
            application_id,
            basis="UNVERIFIED_APPLICATION_ROUTE",
            route_id=route_id,
        )
    return {
        "status": "VERIFIED",
        "basis": TRUSTED_APPLICABILITY_BASIS_VERIFIED_ATS_ROUTE,
        "application_id": application_id,
        "route_id": route_id,
        "provider": provider,
        "tenant_sha256": hashlib.sha256(tenant.encode("utf-8")).hexdigest(),
    }


class ApplicationEmployerTenantApplicability:
    """Application-owned authority passed to the pure evaluator.

    The evaluator never accepts a caller-supplied dictionary as trusted
    evidence; only this server-resolved object can produce a trusted record.
    """

    def __init__(self, resolution: dict):
        self._resolution = dict(resolution)

    def resolve_employer_tenant_applicability(self) -> dict | None:
        if self._resolution.get("status") != "VERIFIED":
            return None
        return {
            "provider": self._resolution["provider"],
            "basis": self._resolution["basis"],
            "route_id": self._resolution["route_id"],
            "tenant_sha256": self._resolution["tenant_sha256"],
        }
