"""Preserve source provenance while planning genuinely distinct application routes."""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.applications.form_review_providers import normalize_application_route
from services.dedupe.signals import canonical_application_url


FIRST_PARTY_PROVIDERS = {
    "greenhouse",
    "lever",
    "ashby",
    "workday",
    "workable",
    "smartrecruiters",
    "jobvite",
    "icims",
    "successfactors",
    "oracle",
    "mock-ats",
}

TRUSTED_INTEGRATED_BOARD_PROVIDERS = {"remotive", "remoteok", "remote_ok", "wwr"}
APPLICATION_REDIRECT_CAPABILITY = "APPLICATION_REDIRECT"


def route_authority(route):
    explicit = str(route.get("authority") or "").upper()
    if explicit in {"VERIFIED_EMPLOYER", "VERIFIED_ATS", "TRUSTED_INTEGRATED_BOARD",
                    "DIRECT_EMPLOYER", "AGGREGATOR", "UNKNOWN"}:
        return explicit
    provider = str(route.get("provider") or "").casefold()
    if provider in FIRST_PARTY_PROVIDERS:
        # A provider label identifies a platform, not this employer's tenant.
        return "UNKNOWN"
    if provider in {"employer", "company", "direct-employer"}:
        return "UNKNOWN"
    return "AGGREGATOR"


def route_underlying_key(route):
    tenant = str(route.get("tenant") or "").strip().casefold()
    requisition = str(route.get("requisition") or "").strip().casefold()
    company = str(route.get("company_id") or "").strip().casefold()
    if company and requisition:
        return "employer:" + company + ":" + requisition
    if tenant and requisition:
        return "ats:" + tenant + ":" + requisition
    url = canonical_application_url(route.get("url") or route.get("application_url"))
    if url:
        return "url:" + url
    identifier = str(route.get("id") or "").strip()
    if identifier:
        return "route:" + identifier
    raise ValueError("APPLICATION_ROUTE_IDENTITY_UNAVAILABLE")


def distinct_route_options(routes):
    if not isinstance(routes, list):
        raise ValueError("APPLICATION_ROUTES_INVALID")
    groups = {}
    rank = {
        "UNKNOWN": 0,
        "AGGREGATOR": 10,
        "TRUSTED_INTEGRATED_BOARD": 15,
        "DIRECT_EMPLOYER": 20,
        "VERIFIED_ATS": 30,
        "VERIFIED_EMPLOYER": 40,
    }
    for route in routes:
        if not isinstance(route, dict) or not route.get("id"):
            raise ValueError("APPLICATION_ROUTE_INVALID")
        key = route_underlying_key(route)
        authority = route_authority(route)
        row = {**route, "underlying_key": key, "authority": authority}
        group = groups.setdefault(key, [])
        group.append(row)
    result = []
    for key, group in groups.items():
        preferred = max(group, key=lambda row: (
            rank[row["authority"]], bool(row.get("preferred_by_profile")), str(row.get("id"))))
        result.append({
            "underlying_key": key,
            "preferred_route": preferred,
            "aliases": sorted(group, key=lambda row: str(row.get("id"))),
        })
    return sorted(result, key=lambda row: row["underlying_key"])


def plan_application_routes(routes, mode="DEFAULT", route_id=None, preference="PREFER_VERIFIED"):
    mode = str(mode or "DEFAULT").upper()
    preference = str(preference or "PREFER_VERIFIED").upper()
    if preference not in {"PREFER_VERIFIED", "USER_CHOICE"}:
        raise ValueError("APPLICATION_ROUTE_PREFERENCE_INVALID")
    if mode == "DEFAULT" and preference == "USER_CHOICE":
        raise ValueError("APPLICATION_ROUTE_SELECTION_REQUIRED")
    options = distinct_route_options(routes)
    if not options:
        raise ValueError("APPLICATION_ROUTE_UNAVAILABLE")
    by_id = {
        str(route["id"]): option
        for option in options
        for route in option["aliases"]
    }
    if mode == "THIS_ROUTE":
        if not route_id or str(route_id) not in by_id:
            raise ValueError("APPLICATION_ROUTE_SELECTION_INVALID")
        option = by_id[str(route_id)]
        requested = next(route for route in option['aliases'] if str(route['id']) == str(route_id))
        selected = [{**option, 'preferred_route': requested}]
    elif mode == "EMPLOYER_SITE":
        candidates = [
            option for option in options
            if option["preferred_route"]["authority"] in {"VERIFIED_EMPLOYER", "VERIFIED_ATS", "DIRECT_EMPLOYER"}
        ]
        if not candidates:
            raise ValueError("EMPLOYER_APPLICATION_ROUTE_UNAVAILABLE")
        selected = [max(
            candidates,
            key=lambda option: (
                {"DIRECT_EMPLOYER": 20, "TRUSTED_INTEGRATED_BOARD": 15,
                 "VERIFIED_ATS": 30, "VERIFIED_EMPLOYER": 40}[
                    option["preferred_route"]["authority"]
                ],
                option["underlying_key"],
            ),
        )]
    elif mode == "ALL_DISTINCT":
        selected = options
    elif mode == "DEFAULT":
        selected = [max(
            options,
            key=lambda option: (
                {"UNKNOWN": 0, "AGGREGATOR": 10, "TRUSTED_INTEGRATED_BOARD": 15,
                 "DIRECT_EMPLOYER": 20, "VERIFIED_ATS": 30, "VERIFIED_EMPLOYER": 40}[
                    option["preferred_route"]["authority"]
                ],
                bool(option["preferred_route"].get("preferred_by_profile")),
                option["underlying_key"],
            ),
        )]
    else:
        raise ValueError("APPLICATION_ROUTE_MODE_INVALID")
    selected = [
        ({**option, "direct_employer_resolution": direct_employer_route_discovery(
            routes, option["preferred_route"]["id"],
        )} if option["preferred_route"]["authority"] == "AGGREGATOR" else option)
        for option in selected
    ]
    return {
        "mode": mode,
        "selected": selected,
        "distinct_count": len(options),
        "all_options": options,
    }


def qualify_route_authority(connection, routes):
    """Annotate routes only from exact, persisted employer, ATS, or board evidence."""
    result = [dict(route) for route in routes]
    if not result:
        return result

    job_ids = sorted({route.get("job_id") for route in result if route.get("job_id") is not None})
    company_ids = sorted({route.get("company_id") for route in result
                          if route.get("company_id") is not None})
    company_by_job = {}
    if job_ids:
        company_by_job = dict(connection.execute(
            select(m.jobs.c.id, m.jobs.c.company_id).where(m.jobs.c.id.in_(job_ids))
        ).all())

    domains_by_company = {}
    if company_ids:
        for company_id, domain in connection.execute(
                select(m.company_domains.c.company_id, m.company_domains.c.domain).where(
                    m.company_domains.c.company_id.in_(company_ids),
                    m.company_domains.c.verified.is_(True),
                )).all():
            domains_by_company.setdefault(company_id, []).append(domain)

    tenants_by_route_identity = {}
    if company_ids:
        tenants = connection.execute(select(m.company_ats_tenants).where(
            m.company_ats_tenants.c.company_id.in_(company_ids),
        ).order_by(m.company_ats_tenants.c.id)).mappings()
        for tenant in tenants:
            key = (tenant["company_id"], tenant["provider"], tenant["tenant_identifier"])
            tenants_by_route_identity.setdefault(key, []).append(dict(tenant))

    trusted_job_ids = sorted({route.get("job_id") for route in result
                              if route.get("job_id") is not None
                              and str(route.get("provider") or "").casefold()
                              in TRUSTED_INTEGRATED_BOARD_PROVIDERS})
    integrated_board_evidence = set()
    if trusted_job_ids:
        source_rows = connection.execute(select(
            m.postings.c.job_id,
            m.postings.c.application_url,
            m.company_sources.c.company_id,
            m.company_sources.c.provider.label("source_provider"),
            m.company_sources.c.tenant.label("source_tenant"),
            m.job_sources.c.provider.label("collector_provider"),
            m.job_sources.c.tenant.label("collector_tenant"),
            m.job_sources.c.capabilities,
        ).select_from(
            m.postings.join(m.company_sources, m.postings.c.source == m.company_sources.c.endpoint)
            .join(m.job_sources, m.company_sources.c.collector_source_id == m.job_sources.c.id)
        ).where(m.postings.c.job_id.in_(trusted_job_ids))).mappings()
        for source in source_rows:
            capabilities = source["capabilities"]
            if (isinstance(capabilities, dict)
                    and isinstance(capabilities.get("capabilities"), list)
                    and APPLICATION_REDIRECT_CAPABILITY in capabilities["capabilities"]):
                integrated_board_evidence.add((
                    source["job_id"], source["application_url"], source["company_id"],
                    source["source_provider"], source["source_tenant"],
                    source["collector_provider"], source["collector_tenant"],
                ))

    for route in result:
        route["authority"] = route_authority(route)
        canonical_company_id = company_by_job.get(route.get("job_id"))
        if canonical_company_id is None or canonical_company_id != route.get("company_id"):
            route["authority"] = "UNKNOWN"
            continue
        parsed = urlsplit(str(route.get("url") or ""))
        host = (parsed.hostname or "").casefold().rstrip(".")
        domains = domains_by_company.get(route["company_id"], [])
        normalized_domains = [str(domain).casefold().rstrip(".") for domain in domains]
        if host and any(host == domain or host.endswith("." + domain) for domain in normalized_domains):
            route["authority"] = "VERIFIED_EMPLOYER"
            continue
        tenants = tenants_by_route_identity.get((
            route["company_id"], route["provider"], route["tenant"],
        ), [])
        if route['provider'] in {'greenhouse', 'lever'}:
            from services.dedupe.route_redirects import qualified_ats_tenant
            if qualified_ats_tenant(str(route.get('url') or ''),
                                    tenants) is None:
                continue
        if (route["provider"] in FIRST_PARTY_PROVIDERS and len(tenants) == 1
                and 0.75 <= float(tenants[0]["confidence"]) <= 1.0
                and isinstance(tenants[0]["evidence"], list)
                and any(isinstance(item, str) and item.strip() for item in tenants[0]["evidence"])):
            route["authority"] = "VERIFIED_ATS"
            continue
        provider = str(route.get("provider") or "").casefold()
        tenant = str(route.get("tenant") or "").casefold()
        evidence_key = (route.get("job_id"), route.get("url"), route.get("company_id"),
                        provider, tenant, provider, tenant)
        if (provider in TRUSTED_INTEGRATED_BOARD_PROVIDERS
                and evidence_key in integrated_board_evidence):
            route["authority"] = "TRUSTED_INTEGRATED_BOARD"
    return result


def save_verified_redirect_destination(connection, source_route, resolution):
    """Persist one freshly verified redirect candidate without selecting it."""
    status = str(resolution.get("status") or "")
    if status == "RESOLVED_ATS_ROUTE":
        provider = str(resolution.get("provider") or "").casefold()
        tenant = str(resolution.get("tenant") or "").strip()
        expected_authority = "VERIFIED_ATS"
        if provider not in FIRST_PARTY_PROVIDERS or not tenant:
            raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED")
    elif status == "RESOLVED_EMPLOYER_ROUTE":
        provider = "employer"
        tenant = ""
        expected_authority = "VERIFIED_EMPLOYER"
    else:
        raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED")

    url = str(resolution.get("candidate_url") or "")
    parsed = urlsplit(url)
    if (len(url) > 2000 or parsed.scheme.casefold() != "https" or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED")
    try:
        parsed.port
    except ValueError:
        raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED") from None

    company_id = str(source_route["company_id"])
    job_id = str(source_route["job_id"])
    existing = connection.execute(select(m.routes).where(
        m.routes.c.job_id == job_id,
        m.routes.c.company_id == company_id,
        m.routes.c.provider == provider,
        m.routes.c.tenant == tenant,
        m.routes.c.url == url,
    )).mappings().first()
    if existing is not None:
        if qualify_route_authority(connection, [dict(existing)])[0]["authority"] != expected_authority:
            raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED")
        return {"route_id": str(existing["id"]), "created": False}

    # The route table requires a requisition key. This opaque, stable key keeps
    # redirected routes distinct without claiming the aggregator ID is an ATS ID.
    requisition = "redirect-" + hashlib.sha256(
        f"{job_id}\n{url}".encode("utf-8")
    ).hexdigest()[:48]
    route = {
        "id": identity("verified-redirect-route", company_id, job_id, provider, tenant, url),
        "job_id": job_id,
        "company_id": company_id,
        "provider": provider,
        "tenant": tenant,
        "requisition": requisition,
        "url": url,
    }
    if qualify_route_authority(connection, [route])[0]["authority"] != expected_authority:
        raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED")
    insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}.get(connection.dialect.name)
    if insert is None:
        raise ValueError("ROUTE_DESTINATION_STORAGE_UNSUPPORTED")
    inserted_id = connection.execute(
        insert(m.routes).values(**route).on_conflict_do_nothing().returning(m.routes.c.id)
    ).scalar_one_or_none()
    created = inserted_id == route["id"]
    saved = connection.execute(select(m.routes).where(
        m.routes.c.id == route["id"],
    )).mappings().one_or_none()
    if saved is None:
        raise ValueError("ROUTE_DESTINATION_CONFLICT")
    if any(saved[key] != route[key] for key in (
            "id", "job_id", "company_id", "provider", "tenant", "requisition", "url")):
        raise ValueError("ROUTE_DESTINATION_CONFLICT")
    if qualify_route_authority(connection, [dict(saved)])[0]["authority"] != expected_authority:
        raise ValueError("ROUTE_DESTINATION_NOT_VERIFIED")
    return {"route_id": str(saved["id"]), "created": created}


def direct_employer_route_discovery(routes, source_route_id):
    """Resolve a listing to an already-known, verified ATS sibling by exact job identity.

    This is a local evidence lookup, not an HTTP redirect fetch. It never rewrites the
    requested route; callers must preserve a user's explicit route choice.
    """
    if not isinstance(routes, list):
        raise ValueError("APPLICATION_ROUTES_INVALID")
    source = next((route for route in routes if str(route.get("id")) == str(source_route_id)), None)
    if source is None:
        raise ValueError("APPLICATION_ROUTE_SELECTION_INVALID")
    if route_authority(source) != "AGGREGATOR":
        return {"status": "NOT_AGGREGATOR", "source_route_id": str(source_route_id),
                "candidate_route_ids": []}
    source_key = route_underlying_key(source)
    candidates = sorted(
        str(route["id"]) for route in routes
        if str(route.get("id")) != str(source_route_id)
        and route_authority(route) == "VERIFIED_ATS"
        and route_underlying_key(route) == source_key
    )
    status = "ATS_CANDIDATE_FOUND" if len(candidates) == 1 else "AMBIGUOUS" if candidates else "UNRESOLVED"
    return {"status": status, "source_route_id": str(source_route_id),
            "candidate_route_ids": candidates}


def load_job_routes(store, job_id, profile_id=None):
    with store.engine.connect() as connection:
        routes = [
            dict(row)
            for row in connection.execute(
                select(m.routes).where(m.routes.c.job_id == job_id).order_by(m.routes.c.id)
            ).mappings()
        ]
        qualified = qualify_route_authority(connection, routes)
        preferred = set()
        if profile_id:
            company_ids = {route["company_id"] for route in qualified}
            if len(company_ids) == 1:
                from services.dedupe.route_trust import preferred_route_identities
                preferred = preferred_route_identities(store, profile_id, next(iter(company_ids)))
        for route in qualified:
            route["preferred_by_profile"] = (route["provider"], route["tenant"]) in preferred
        for route in qualified:
            if route["authority"] == "AGGREGATOR":
                route["direct_employer_resolution"] = direct_employer_route_discovery(
                    qualified, route["id"])
        return qualified


def persist_route_choices(connection, application_id, route_plan):
    selected = route_plan["selected"]
    for option in selected:
        route = option["preferred_route"]
        key = option["underlying_key"]
        resolution = option.get("direct_employer_resolution")
        # This is preparation evidence only. Submission admission must perform
        # its own fresh bounded check and must never authorize from this state.
        state = ("PREPARATION_" + resolution["status"]
                 if isinstance(resolution, dict) else "PLANNED")
        identifier = identity("application-route-choice", application_id, key)
        upsert(connection, m.application_route_choices, {
            "id": identifier,
            "application_id": application_id,
            "route_id": route["id"],
            "underlying_key": key,
            "requested_mode": route_plan["mode"],
            "state": state,
            "created_at": now(),
        })
    return [option["preferred_route"]["id"] for option in selected]


def list_route_choices(store, application_id):
    with store.engine.connect() as connection:
        return [
            dict(row)
            for row in connection.execute(
                select(m.application_route_choices).where(
                    m.application_route_choices.c.application_id == application_id
                ).order_by(m.application_route_choices.c.id)
            ).mappings()
        ]


def source_provenance_inventory(postings):
    return [
        {
            "posting_id": row.get("id"),
            "source": row.get("source"),
            "source_job_id": row.get("source_job_id"),
            "source_url": row.get("source_url"),
            "application_url": row.get("application_url"),
            "fetched_at": row.get("fetched_at"),
        }
        for row in postings
    ]


CHANNEL_POLICIES = frozenset({"SINGLE_APPLICATION", "SEPARATE_APPLICATIONS"})


def validate_application_channel_policy(value):
    if value is None:
        return "SINGLE_APPLICATION"
    if not isinstance(value, str) or value.upper() not in CHANNEL_POLICIES:
        raise ValueError("APPLICATION_CHANNEL_POLICY_INVALID")
    return value.upper()


def application_channel_policy(profile):
    preferences = (profile or {}).get("preferences") or {}
    return validate_application_channel_policy(
        preferences.get("application_channel_policy")
    )


def route_channel_proof(route):
    """Return an evidence-backed distinct submission channel key, or None.

    Only qualified verified ATS or verified employer routes prove a distinct
    submission system. Aggregator redirects, trusted boards and unknown routes
    remain planning aliases and never justify a separate application.
    """
    if not isinstance(route, Mapping):
        return None
    authority = str(route.get("authority") or "").upper()
    if authority not in {"VERIFIED_ATS", "VERIFIED_EMPLOYER"}:
        return None
    company_id = route.get("company_id")
    if (not isinstance(company_id, str) or not company_id.strip()
            or len(company_id) > 128):
        return None
    if authority == "VERIFIED_ATS":
        normalized = canonical_ats_identity(route)
        if normalized is not None:
            payload = [
                normalized["company_id"],
                str(normalized["provider"]).casefold(),
                str(normalized["tenant"]).casefold(),
                str(normalized["requisition"]).casefold(),
            ]
            return "ats:" + json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        provider = route.get("provider")
        tenant = route.get("tenant")
        requisition = route.get("requisition")
        if (not isinstance(provider, str) or not provider
                or len(provider) > 64
                or provider.casefold() not in FIRST_PARTY_PROVIDERS
                or not isinstance(tenant, str) or not tenant.strip()
                or len(tenant) > 128
                or not isinstance(requisition, str) or not requisition.strip()
                or len(requisition) > 128
                or requisition.casefold().startswith("redirect-")
                or any(ord(character) < 32 or character.isspace()
                       for character in provider + tenant + requisition)):
            return None
        payload = [
            company_id,
            provider.casefold(),
            tenant.casefold(),
            requisition.casefold(),
        ]
        return "ats:" + json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
    canonical = canonical_application_url(route.get("url"))
    if not isinstance(canonical, str) or not canonical or len(canonical) > 2000:
        return None
    return "employer:" + json.dumps(
        [company_id, canonical], separators=(",", ":"), ensure_ascii=True,
    )


def same_application_channel(route_a, route_b):
    """Return whether two routes resolve to the same application channel."""
    proof_a = route_channel_proof(route_a)
    proof_b = route_channel_proof(route_b)
    if proof_a is not None and proof_b is not None:
        return proof_a == proof_b
    try:
        return route_underlying_key(route_a) == route_underlying_key(route_b)
    except (TypeError, ValueError, AttributeError):
        return False


def distinct_proven_channels(route_a, route_b):
    """True only when both routes prove genuinely different submission systems."""
    proof_a = route_channel_proof(route_a)
    proof_b = route_channel_proof(route_b)
    return proof_a is not None and proof_b is not None and proof_a != proof_b


def application_channel_id(job_id, profile_id, route):
    proof = route_channel_proof(route)
    if proof is None:
        raise ValueError("APPLICATION_CHANNEL_EVIDENCE_REQUIRED")
    return identity("application-channel", job_id, profile_id, proof)


def plan_preparation_application(
        job_id, profile_id, target_route, existing_applications,
        routes_by_id, policy="SINGLE_APPLICATION"):
    """Choose the existing or new application representing the target channel.

    The legacy deterministic application ID remains the first application for a
    job/profile. Additional separate channel applications receive a channel
    scoped deterministic ID only when the user policy allows separate
    applications and the persisted evidence proves a different system.
    """
    policy = validate_application_channel_policy(policy)
    ordered = sorted(
        (dict(application) for application in existing_applications),
        key=lambda application: (
            str(application.get("created_at") or ""), str(application.get("id") or ""),
        ),
    )
    if not ordered:
        return {
            "application_id": identity(job_id, profile_id),
            "existing": None,
            "mode": "NEW_PRIMARY",
            "channel_key": route_channel_proof(target_route),
        }
    matches = []
    for application in ordered:
        existing_route = routes_by_id.get(application.get("route_id"))
        if (application.get("route_id") == target_route.get("id")
                or (existing_route is not None
                    and same_application_channel(existing_route, target_route))):
            matches.append(application)
    if len(matches) > 1:
        exact = [
            application for application in matches
            if application.get("route_id") == target_route.get("id")
        ]
        if len(exact) != 1:
            raise ValueError("APPLICATION_CHANNEL_AMBIGUOUS")
        matches = exact
    if matches:
        return {
            "application_id": matches[0]["id"],
            "existing": matches[0],
            "mode": "SAME_CHANNEL",
            "channel_key": route_channel_proof(target_route),
        }
    if policy == "SEPARATE_APPLICATIONS":
        for application in ordered:
            existing_route = routes_by_id.get(application.get("route_id"))
            if (existing_route is None
                    or not distinct_proven_channels(existing_route, target_route)):
                raise ValueError("APPLICATION_CHANNEL_EVIDENCE_REQUIRED")
        return {
            "application_id": application_channel_id(job_id, profile_id, target_route),
            "existing": None,
            "mode": "NEW_SEPARATE_CHANNEL",
            "channel_key": route_channel_proof(target_route),
        }
    return {
        "application_id": ordered[0]["id"],
        "existing": ordered[0],
        "mode": "SAME_APPLICATION_ROUTE_CHANGE",
        "channel_key": route_channel_proof(target_route),
    }


def canonical_ats_identity(route):
    """Derive optional canonical ATS identity for a verified ATS route."""
    if not isinstance(route, Mapping) or route.get("authority") != "VERIFIED_ATS":
        return None
    company_id = route.get("company_id")
    provider = route.get("provider")
    tenant = route.get("tenant")
    url = route.get("url")
    if (not isinstance(company_id, str) or not company_id or len(company_id) > 128
            or not isinstance(provider, str) or not provider or len(provider) > 64
            or not isinstance(tenant, str) or not tenant or len(tenant) > 128
            or not isinstance(url, str) or not url or len(url) > 2048):
        return None
    provider_key = provider.casefold()
    route_metadata = {"tenant": tenant}
    if provider_key == "ashby":
        requisition = route.get("requisition")
        if not isinstance(requisition, str) or not requisition or len(requisition) > 128:
            return None
        route_metadata["requisition"] = requisition
    normalized = normalize_application_route(
        provider_key,
        url,
        route_metadata=route_metadata,
    )
    if not isinstance(normalized, Mapping):
        return None
    norm_provider = normalized.get("provider")
    norm_tenant = normalized.get("tenant")
    norm_requisition = normalized.get("requisition")
    if (not isinstance(norm_provider, str) or not norm_provider or len(norm_provider) > 64
            or not isinstance(norm_tenant, str) or not norm_tenant or len(norm_tenant) > 128
            or not isinstance(norm_requisition, str) or not norm_requisition or len(norm_requisition) > 128):
        return None
    if norm_provider.casefold() != provider_key or norm_tenant.casefold() != tenant.casefold():
        return None
    return {
        "company_id": company_id,
        "provider": norm_provider,
        "tenant": norm_tenant,
        "requisition": norm_requisition,
    }


def project_route_canonical_ats_identity(route):
    """Return a read-model copy of route with optional canonical_ats_identity."""
    projected = dict(route)
    projected.pop("canonical_ats_identity", None)
    ats_identity = canonical_ats_identity(projected)
    if ats_identity is not None:
        projected["canonical_ats_identity"] = ats_identity
    return projected


def _project_option_canonical_ats_identity(option, cache):
    def project_cached(route):
        key = id(route)
        if key not in cache:
            cache[key] = project_route_canonical_ats_identity(route)
        return dict(cache[key])

    projected = dict(option)
    if isinstance(projected.get("preferred_route"), Mapping):
        projected["preferred_route"] = project_cached(projected["preferred_route"])
    if isinstance(projected.get("aliases"), list):
        projected["aliases"] = [project_cached(alias) for alias in projected["aliases"]]
    return projected


def project_route_plan_canonical_ats_identity(plan):
    """Project canonical_ats_identity onto a planned routes read response."""
    projected = dict(plan)
    cache = {}
    if isinstance(projected.get("selected"), list):
        projected["selected"] = [
            _project_option_canonical_ats_identity(option, cache)
            for option in projected["selected"]
        ]
    if isinstance(projected.get("all_options"), list):
        projected["all_options"] = [
            _project_option_canonical_ats_identity(option, cache)
            for option in projected["all_options"]
        ]
    return projected
