"""Profile/job/route-scoped blocked-redirect Greenhouse ATS discovery endpoint."""
from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.company_discovery.requests import (
    _fixture,
    _personal,
    _status,
    _validate_blocked_ats_hint,
    record_blocked_ats_discovery_request,
)
from services.dedupe.route_redirects import resolve_aggregator_redirect
from services.dedupe.routes import route_authority
from services.company_discovery.verified_route_intents import (
    approve_verified_route_discovery_intent,
    dismiss_verified_route_discovery_intent,
    read_verified_route_discovery_intent,
    read_verified_route_discovery_intents_for_source,
)


class RouteDiscoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_profile_version: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")


class VerifiedRouteIntentReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_profile_version: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    revision: int = Field(ge=1)


def _load_bound_context(
    store,
    connection,
    *,
    profile_id: str,
    expected_profile_version: str,
    job_id: str,
    route_id: str,
    lock: bool = False,
) -> dict[str, Any]:
    if not _personal(connection) and not _fixture(connection):
        raise HTTPException(409, "DISCOVERY_OPERATION_MODE_UNSUPPORTED")
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        raise HTTPException(404, "Profile not found") from None
    if profile["version"] != expected_profile_version:
        raise HTTPException(409, "PROFILE_VERSION_STALE")
    preferences = profile.get("preferences") or {}
    policy = preferences.get("company_discovery") or {}
    if policy.get("company_discovery_enabled", True) is not True:
        raise HTTPException(409, "COMPANY_DISCOVERY_DISABLED")

    job_query = select(m.jobs).where(m.jobs.c.id == job_id)
    if lock and connection.dialect.name == "postgresql":
        job_query = job_query.with_for_update(read=True, skip_locked=True)
    job = connection.execute(job_query).mappings().one_or_none()
    if job is None:
        raise HTTPException(404, "Job not found")
    if (job["attributes"] or {}).get("fictional"):
        raise HTTPException(409, "FICTIONAL_JOB_NOT_ELIGIBLE")

    match = connection.execute(
        select(m.matches.c.id).where(
            m.matches.c.job_id == job_id,
            m.matches.c.profile_id == profile_id,
            m.matches.c.profile_version == expected_profile_version,
        )
    ).scalar_one_or_none()
    if match is None:
        prior_match = connection.execute(
            select(m.matches.c.id).where(
                m.matches.c.job_id == job_id,
                m.matches.c.profile_id == profile_id,
            ).limit(1)
        ).first()
        if prior_match is not None:
            raise HTTPException(409, "JOB_MATCH_STALE")
        raise HTTPException(404, "Job match not found")

    route_query = select(m.routes).where(m.routes.c.id == route_id, m.routes.c.job_id == job_id)
    if lock and connection.dialect.name == "postgresql":
        route_query = route_query.with_for_update(read=True, skip_locked=True)
    route_row = connection.execute(route_query).mappings().one_or_none()
    if route_row is None:
        raise HTTPException(404, "Saved application route not found")
    route = dict(route_row)
    if route["company_id"] != job["company_id"]:
        raise HTTPException(409, "ROUTE_COMPANY_MISMATCH")
    if route_authority(route) != "AGGREGATOR":
        raise HTTPException(409, "Only an aggregator route can be checked")

    selected_candidate_id = ((job["attributes"] or {}).get("source_resolution") or {}).get(
        "selected_candidate_id"
    )
    if not isinstance(selected_candidate_id, str) or not selected_candidate_id:
        raise HTTPException(409, "SELECTED_CANDIDATE_MISSING")

    candidate_query = select(m.posting_value_candidates).where(
        m.posting_value_candidates.c.id == selected_candidate_id
    )
    if lock and connection.dialect.name == "postgresql":
        candidate_query = candidate_query.with_for_update(read=True, skip_locked=True)
    candidate = connection.execute(candidate_query).mappings().one_or_none()
    if candidate is None:
        raise HTTPException(409, "SELECTED_CANDIDATE_MISSING")

    posting_query = select(m.postings).where(m.postings.c.id == candidate["posting_id"])
    if lock and connection.dialect.name == "postgresql":
        posting_query = posting_query.with_for_update(read=True, skip_locked=True)
    posting = connection.execute(posting_query).mappings().one_or_none()
    if posting is None or posting["job_id"] != job_id:
        raise HTTPException(409, "POSTING_BINDING_INVALID")
    if (
        candidate["application_url"] != route["url"]
        or posting["application_url"] != route["url"]
    ):
        raise HTTPException(409, "ROUTE_POSTING_URL_MISMATCH")

    source_query = select(m.company_sources).where(
        m.company_sources.c.id == candidate["company_source_id"]
    )
    if lock and connection.dialect.name == "postgresql":
        source_query = source_query.with_for_update(read=True, skip_locked=True)
    source = connection.execute(source_query).mappings().one_or_none()
    if source is None or source["company_id"] != job["company_id"]:
        raise HTTPException(409, "SOURCE_BINDING_INVALID")
    if source["enabled"] is not True:
        raise HTTPException(409, "DISCOVERY_SOURCE_DISABLED")

    domain_query = select(m.company_domains.c.domain).where(
        m.company_domains.c.company_id == job["company_id"],
        m.company_domains.c.verified.is_(True),
    )
    if lock and connection.dialect.name == "postgresql":
        domain_query = domain_query.with_for_update(read=True, skip_locked=True)
    domains = sorted(connection.execute(domain_query).scalars().all())
    tenant_query = select(m.company_ats_tenants).where(
        m.company_ats_tenants.c.company_id == job["company_id"]
    )
    if lock and connection.dialect.name == "postgresql":
        tenant_query = tenant_query.with_for_update(read=True, skip_locked=True)
    tenants = sorted(
        (dict(row) for row in connection.execute(tenant_query).mappings()),
        key=lambda row: (
            str(row.get("provider") or ""),
            str(row.get("tenant_identifier") or ""),
            str(row.get("id") or ""),
        ),
    )
    return {
        "profile": profile,
        "job": dict(job),
        "route": route,
        "selected_candidate_id": selected_candidate_id,
        "source_id": source["id"],
        "domains": domains,
        "tenants": tenants,
    }


_ALLOWED_RESOLVER_STATUSES = frozenset({
    "RESOLVED_EMPLOYER_ROUTE",
    "RESOLVED_ATS_ROUTE",
    "UNRESOLVED",
    "BLOCKED",
})


def _sanitized_resolver_payload(result: dict[str, Any]) -> dict[str, Any]:
    status = result.get("status")
    if status not in _ALLOWED_RESOLVER_STATUSES:
        raise HTTPException(502, "DISCOVERY_RESOLVER_STATUS_INVALID")
    payload: dict[str, Any] = {"status": status}
    if status == "BLOCKED" and isinstance(result.get("reason"), str) and result["reason"]:
        payload["reason"] = result["reason"]
    if status == "RESOLVED_ATS_ROUTE":
        for key in ("provider", "tenant"):
            if key in result:
                payload[key] = result[key]
    return payload


def create_company_route_discovery_router(
    store,
    *,
    resolver: Callable[..., dict[str, Any]] | None = None,
) -> APIRouter:
    """Create the profile/job/route-scoped blocked-ATS discovery router."""
    router = APIRouter()
    probe = resolver or resolve_aggregator_redirect

    @router.get("/profiles/{profile_id}/verified-route-discovery-intents/{request_id}")
    def read_verified_route_intent(
        profile_id: str,
        request_id: str,
        expected_profile_version: str = Query(min_length=1, max_length=128, pattern=r"^\S+$"),
    ) -> dict[str, Any]:
        try:
            with store.engine.connect() as connection:
                receipt = read_verified_route_discovery_intent(
                    connection, store, profile_id=profile_id,
                    profile_version=expected_profile_version, request_id=request_id,
                )
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        if receipt is None:
            raise HTTPException(404, "Verified route discovery intent not found")
        return receipt

    @router.get("/profiles/{profile_id}/jobs/{job_id}/routes/{route_id}/verified-route-discovery-intents")
    def read_verified_route_intents_for_route(
        profile_id: str,
        job_id: str,
        route_id: str,
        expected_profile_version: str = Query(min_length=1, max_length=128, pattern=r"^\S+$"),
    ) -> list[dict[str, Any]]:
        try:
            with store.engine.connect() as connection:
                return read_verified_route_discovery_intents_for_source(
                    connection, store, profile_id=profile_id,
                    profile_version=expected_profile_version,
                    job_id=job_id, source_route_id=route_id,
                )
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.post("/profiles/{profile_id}/verified-route-discovery-intents/{request_id}/approve")
    def approve_verified_route_intent(
        profile_id: str,
        request_id: str,
        body: VerifiedRouteIntentReviewRequest,
    ) -> dict[str, Any]:
        try:
            with store.engine.begin() as connection:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                return approve_verified_route_discovery_intent(
                    connection, store, profile_id=profile_id,
                    profile_version=body.expected_profile_version,
                    request_id=request_id, revision=body.revision,
                )
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.post("/profiles/{profile_id}/verified-route-discovery-intents/{request_id}/dismiss")
    def dismiss_verified_route_intent(
        profile_id: str,
        request_id: str,
        body: VerifiedRouteIntentReviewRequest,
    ) -> dict[str, Any]:
        try:
            with store.engine.begin() as connection:
                if connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                return dismiss_verified_route_discovery_intent(
                    connection, store, profile_id=profile_id,
                    profile_version=body.expected_profile_version,
                    request_id=request_id, revision=body.revision,
                )
        except ValueError as error:
            raise HTTPException(409, str(error)) from None

    @router.post("/profiles/{profile_id}/jobs/{job_id}/routes/{route_id}/discover-blocked-ats")
    def discover_blocked_ats_from_route(
        profile_id: str,
        job_id: str,
        route_id: str,
        body: RouteDiscoveryRequest,
    ) -> dict[str, Any]:
        with store.engine.connect() as connection:
            initial = _load_bound_context(
                store,
                connection,
                profile_id=profile_id,
                expected_profile_version=body.expected_profile_version,
                job_id=job_id,
                route_id=route_id,
                lock=False,
            )

        result = probe(
            initial["route"]["url"],
            verified_domains=initial["domains"],
            ats_tenants=initial["tenants"],
            include_ats_hint=True,
        )
        response_payload: dict[str, Any] = {
            "profile_id": profile_id,
            "job_id": job_id,
            "route_id": route_id,
            **_sanitized_resolver_payload(result),
            "discovery_request": None,
        }
        raw_hint = result.get("ats_hint")
        if (
            result.get("status") != "BLOCKED"
            or result.get("reason") != "REDIRECT_BLOCKED"
            or raw_hint is None
        ):
            return response_payload

        try:
            ats_hint = _validate_blocked_ats_hint(raw_hint)
        except ValueError:
            return response_payload
        response_payload["ats_hint"] = {
            "provider": ats_hint["provider"],
            "tenant": ats_hint["tenant"],
            "verified": False,
        }

        with store.engine.begin() as connection:
            current = _load_bound_context(
                store,
                connection,
                profile_id=profile_id,
                expected_profile_version=body.expected_profile_version,
                job_id=job_id,
                route_id=route_id,
                lock=True,
            )
            if (
                current["route"]["url"] != initial["route"]["url"]
                or current["selected_candidate_id"] != initial["selected_candidate_id"]
                or current["source_id"] != initial["source_id"]
                or current["job"]["company_id"] != initial["job"]["company_id"]
                or current["domains"] != initial["domains"]
                or current["tenants"] != initial["tenants"]
            ):
                raise HTTPException(409, "DISCOVERY_SNAPSHOT_CHANGED")

            try:
                request_id = record_blocked_ats_discovery_request(
                    connection,
                    job_id,
                    current["profile"],
                    expected_candidate_id=current["selected_candidate_id"],
                    blocked_ats_hint=ats_hint,
                )
            except ValueError as error:
                raise HTTPException(409, str(error)) from None

            if request_id is not None:
                req = connection.execute(
                    select(m.company_discovery_requests).where(
                        m.company_discovery_requests.c.id == request_id
                    )
                ).mappings().one_or_none()
                if req is not None and req["profile_id"] == profile_id:
                    response_payload["discovery_request"] = {
                        "id": req["id"],
                        "state": req["state"],
                        "status": _status(connection, req),
                        "revision": req["revision"],
                        "reasons": list(req["reasons"]),
                    }
        return response_payload

    return router
