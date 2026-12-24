"""Reuse persisted ATS identity without fetching, detection, or execution authority."""
from collections.abc import Mapping

from sqlalchemy import select

from packages.persistence import models as m
from services.applications.form_review_providers import saved_page_field_review
from services.applications.provider_registry import (
    ApplicationAdapterRegistry,
    configured_application_registry,
)
from services.ats_detection.detector import KNOWN_ATS_PROVIDERS


def _review_adapter(route, provider, registry, *, discovery_tenant=None):
    """Resolve an installed review-first adapter for one ATS route.

    A route whose stored provider names a known ATS is normalized directly.
    When a non-ATS route (for example an aggregator route) was not labelled with
    its ATS provider, a unique trusted company-discovery identity may validate
    the URL instead: the configured adapter must normalize the URL to the exact
    discovered provider and tenant. No URL is rewritten.
    """
    if (registry is None or not isinstance(provider, str)
            or provider == "mock-ats"):
        return None, None
    route_provider = route.get("provider")
    expected_tenant = (discovery_tenant
                       if isinstance(discovery_tenant, str) and discovery_tenant
                       else None)
    if (isinstance(route_provider, str)
            and route_provider.casefold() == provider.casefold()):
        candidate = route
    elif expected_tenant is not None:
        candidate = {"provider": provider, "url": route.get("url")}
    else:
        # Company discovery alone never turns an aggregator URL into an ATS route.
        return None, None
    if registry.get(provider) is None:
        return None, None
    declared = registry.capabilities(provider)
    if not isinstance(declared, Mapping):
        return None, None
    capabilities = {key: value for key, value in declared.items()
                    if isinstance(key, str) and isinstance(value, bool)}
    # Advertise only review-first adapters. Any execution, upload or autofill
    # capability fails closed instead of becoming shared knowledge authority.
    if declared.get("autofill", False) is not False:
        return None, None
    if (capabilities.get("submission") is not False
            or capabilities.get("live_form_interaction") is not False
            or capabilities.get("document_upload") is not False
            or capabilities.get("route_normalization") is not True
            or not (capabilities.get("human_review_for_uncertainty") is True
                    or capabilities.get("human_review_for_unknown_fields") is True)):
        return None, None
    normalized = registry.normalize_route(provider, candidate)
    if not isinstance(normalized, Mapping):
        return None, None
    if expected_tenant is not None:
        normalized_tenant = normalized.get("tenant")
        if (not isinstance(normalized_tenant, str)
                or normalized_tenant.casefold() != expected_tenant.casefold()):
            return None, None
    return provider.casefold(), capabilities


def application_adapter_knowledge_many(connection, routes, *, operation_mode=None,
                                       registry=None):
    """Resolve advisory knowledge for routes with a fixed number of reads.

    Company-only knowledge is advisory: a company's ATS does not establish that
    an aggregator or feed application URL belongs to that ATS. No URL is rewritten
    and no provider string is used as an import path or execution instruction.
    """
    route_rows = [dict(route) for route in routes]
    if not route_rows:
        return []
    selected_registry = (configured_application_registry()
                         if registry is None else registry)
    if not isinstance(selected_registry, ApplicationAdapterRegistry):
        selected_registry = None

    job_ids = sorted({route.get("job_id") for route in route_rows
                      if route.get("job_id") is not None})
    company_by_job = {}
    if job_ids:
        company_by_job = dict(connection.execute(
            select(m.jobs.c.id, m.jobs.c.company_id).where(m.jobs.c.id.in_(job_ids))
        ).all())
    valid_routes = [route for route in route_rows
                    if company_by_job.get(route.get("job_id")) is not None
                    and company_by_job[route.get("job_id")] == route.get("company_id")]
    company_ids = sorted({route["company_id"] for route in valid_routes})

    tenants_by_company = {}
    if company_ids:
        rows = connection.execute(select(m.company_ats_tenants).where(
            m.company_ats_tenants.c.company_id.in_(company_ids),
        ).order_by(m.company_ats_tenants.c.id)).mappings()
        for row in rows:
            tenants_by_company.setdefault(row["company_id"], []).append(dict(row))

    bound_mode = None
    if valid_routes:
        bound_mode = connection.execute(select(m.workspace_identity.c.operation_mode).where(
            m.workspace_identity.c.id == "workspace",
        )).scalar_one_or_none()

    known_providers = KNOWN_ATS_PROVIDERS | {"mock-ats"}
    knowledge_by_route_id = {}
    for route in valid_routes:
        candidates = [{key: row[key] for key in (
            "id", "provider", "tenant_identifier", "organization_identifier",
            "board_identifier", "confidence", "last_seen_at",
        )} for row in tenants_by_company.get(route["company_id"], [])
            if row["provider"] in known_providers
            and isinstance(row["evidence"], list)
            and any(isinstance(item, str) and item.strip() for item in row["evidence"])]
        provider = route["provider"] if route["provider"] in known_providers else None
        matching = [item for item in candidates if item["provider"] == provider
                    and item["tenant_identifier"] == route["tenant"]] if provider else candidates
        # Match the company-source review threshold; a low-confidence observation
        # remains visible for review and must not become established ATS knowledge.
        selected = (matching[0] if len(matching) == 1
                    and 0.75 <= matching[0]["confidence"] <= 1.0 else None)
        basis = "ROUTE_AND_DISCOVERY" if provider and selected else "ROUTE" if provider else (
            "COMPANY_DISCOVERY" if selected else "AMBIGUOUS" if len(matching) > 1
            else "INSUFFICIENT_EVIDENCE" if matching else "UNKNOWN")
        provider = provider or (selected["provider"] if selected else None)
        fixture_adapter = (route["provider"] == "mock-ats" and bound_mode == "FIXTURE"
                           and operation_mode in (None, "FIXTURE"))
        discovery_tenant = selected["tenant_identifier"] if selected else None
        adapter_key, adapter_capabilities = _review_adapter(
            route, provider, selected_registry, discovery_tenant=discovery_tenant,
        )
        if adapter_key and basis == "COMPANY_DISCOVERY":
            basis = "ROUTE_AND_DISCOVERY"
        knowledge_by_route_id[route["id"]] = {
            "route_id": route["id"], "company_id": route["company_id"], "basis": basis,
            "provider": provider, "ats_tenant_id": selected["id"] if selected else None,
            "tenant_identifier": selected["tenant_identifier"] if selected else (
                route["tenant"] if basis == "ROUTE" else None),
            "candidates": matching,
            "adapter_key": "mock-ats" if fixture_adapter else adapter_key,
            "adapter_status": "FIXTURE_ONLY" if fixture_adapter else (
                "REVIEW_REQUIRED" if adapter_key else (
                    "UNSUPPORTED" if provider else "REVIEW_REQUIRED" if matching else "UNKNOWN")),
            "adapter_capabilities": adapter_capabilities,
            "saved_page_field_review": saved_page_field_review(
                adapter_key, registry=selected_registry) if adapter_key else None,
            "external_submission_enabled": False,
        }

    knowledge = []
    for route in route_rows:
        result = knowledge_by_route_id.get(route["id"])
        if result is None:
            result = {
                "route_id": route["id"], "company_id": route["company_id"],
                "basis": "UNKNOWN", "provider": None, "ats_tenant_id": None,
                "tenant_identifier": None, "candidates": [], "adapter_key": None,
                "adapter_status": "UNKNOWN", "adapter_capabilities": None,
                "saved_page_field_review": None,
                "external_submission_enabled": False,
            }
        knowledge.append(result)
    return knowledge


def application_adapter_knowledge(connection, route_id, *, operation_mode=None,
                                  registry=None):
    """Resolve advisory knowledge for one exact route."""
    route = dict(connection.execute(select(m.routes).where(
        m.routes.c.id == route_id,
    )).mappings().one())
    return application_adapter_knowledge_many(
        connection, [route], operation_mode=operation_mode, registry=registry,
    )[0]
