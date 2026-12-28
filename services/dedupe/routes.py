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
    "recruitee",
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
    rank = {
        "UNKNOWN": 0,
        "AGGREGATOR": 10,
        "TRUSTED_INTEGRATED_BOARD": 15,
        "DIRECT_EMPLOYER": 20,
        "VERIFIED_ATS": 30,
        "VERIFIED_EMPLOYER": 40,
    }
    rows = []
    parents = []
    owners = {}
    proof_owners = {}
    underlying_groups = {}

    def find(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[max(left_root, right_root)] = min(left_root, right_root)

    for route in routes:
        if not isinstance(route, dict) or not route.get("id"):
            raise ValueError("APPLICATION_ROUTE_INVALID")
        underlying_key = route_underlying_key(route)
        identity = _qualified_ats_identity(route)
        ats_key = _ats_destination_key(identity) if identity is not None else None
        index = len(rows)
        rows.append({
            **route,
            "underlying_key": underlying_key,
            "authority": route_authority(route),
        })
        parents.append(index)
        underlying_groups.setdefault(underlying_key, []).append((index, ats_key))
        if ats_key is not None:
            token = ("ats", ats_key)
            if token in owners:
                union(index, owners[token])
            else:
                owners[token] = index
        proof = (
            route_channel_proof(rows[index])
            if (ats_key is None
                and str(rows[index].get("authority") or "").upper()
                == "VERIFIED_EMPLOYER")
            else None
        )
        if proof is not None:
            token = ("proof", proof)
            if token in proof_owners:
                union(index, proof_owners[token])
            else:
                proof_owners[token] = index
    for members in underlying_groups.values():
        ats_keys = {key for _, key in members if key is not None}
        if len(ats_keys) <= 1:
            first_index = members[0][0]
            for index, _ in members[1:]:
                union(first_index, index)

    groups = {}
    for index, row in enumerate(rows):
        groups.setdefault(find(index), []).append(row)
    result = []
    for group in groups.values():
        underlying_keys = {row["underlying_key"] for row in group}
        ats_keys = sorted({
            _ats_destination_key(identity)
            for row in group
            if (identity := _qualified_ats_identity(row)) is not None
        })
        has_unverified = any(
            _qualified_ats_identity(row) is None for row in group
        )
        preferred = max(group, key=lambda row: (
            rank[row["authority"]], bool(row.get("preferred_by_profile")), str(row.get("id"))))
        if (str(preferred.get("authority") or "").upper() == "VERIFIED_EMPLOYER"
                and route_channel_proof(preferred) is not None):
            key = canonical_destination_key(preferred)
        elif len(underlying_keys) == 1 and (has_unverified or not ats_keys):
            key = next(iter(underlying_keys))
        elif ats_keys:
            key = ats_keys[0]
        else:
            key = min(underlying_keys)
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
        legacy_keys = _legacy_employer_route_keys(option)
        if legacy_keys:
            rows = list(connection.execute(select(
                m.application_route_choices.c.id,
                m.application_route_choices.c.underlying_key,
            ).where(
                m.application_route_choices.c.application_id == application_id,
                m.application_route_choices.c.underlying_key.in_(
                    sorted(legacy_keys | {key})
                ),
            ).order_by(
                m.application_route_choices.c.created_at,
                m.application_route_choices.c.id,
            )).mappings())
            canonical = [row for row in rows if row["underlying_key"] == key]
            legacy = [row for row in rows if row["underlying_key"] in legacy_keys]
            if canonical:
                for row in legacy:
                    connection.execute(
                        m.application_route_choices.delete().where(
                            m.application_route_choices.c.id == row["id"],
                        ),
                    )
                continue
            if legacy:
                for row in legacy[1:]:
                    connection.execute(
                        m.application_route_choices.delete().where(
                            m.application_route_choices.c.id == row["id"],
                        ),
                    )
                continue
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


def _legacy_employer_route_keys(option):
    """Return legacy stored employer keys equivalent to a canonical option."""
    if not isinstance(option, Mapping):
        return set()
    preferred = option.get("preferred_route")
    key = option.get("underlying_key")
    if (not isinstance(preferred, Mapping)
            or not isinstance(key, str)
            or str(preferred.get("authority") or "").upper()
            != "VERIFIED_EMPLOYER"):
        return set()
    try:
        if canonical_destination_key(preferred) != key:
            return set()
    except (TypeError, ValueError):
        return set()
    aliases = option.get("aliases")
    if not isinstance(aliases, (list, tuple)):
        aliases = [preferred]
    keys = set()
    for alias in aliases:
        if not isinstance(alias, Mapping):
            continue
        try:
            legacy = route_underlying_key(alias)
        except (TypeError, ValueError):
            legacy = None
        if isinstance(legacy, str) and legacy and legacy != key:
            keys.add(legacy)
        canonical_url = canonical_application_url(alias.get("url"))
        if canonical_url:
            url_key = "url:" + canonical_url
            if url_key != key:
                keys.add(url_key)
    return keys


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
    identity = {
        "company_id": company_id,
        "provider": norm_provider,
        "tenant": norm_tenant,
        "requisition": norm_requisition,
    }
    if provider_key == "workday":
        normalized_url = normalized.get("url")
        if not isinstance(normalized_url, str):
            return None
        host = (urlsplit(normalized_url).hostname or "").casefold().rstrip(".")
        labels = host.split(".")
        if (len(labels) != 4 or labels[0] != norm_tenant.casefold()
                or labels[2:] != ["myworkdayjobs", "com"]
                or not labels[1].startswith("wd")
                or not labels[1][2:].isdigit()
                or labels[1][2:].startswith("0")):
            return None
        identity["host"] = host
    return identity


def _qualified_ats_identity(route):
    if not isinstance(route, Mapping):
        return None
    candidate = dict(route)
    if not candidate.get("authority"):
        candidate["authority"] = route_authority(candidate)
    return canonical_ats_identity(candidate)


def _ats_destination_key(identity):
    parts = [
        str(identity["company_id"]).strip().casefold(),
        str(identity["provider"]).strip().casefold(),
        str(identity["tenant"]).strip().casefold(),
        str(identity["requisition"]).strip().casefold(),
    ]
    if isinstance(identity.get("host"), str) and identity["host"]:
        parts.append(identity["host"].strip().casefold())
    return "ats:" + ":".join(parts)


def canonical_destination_key(route):
    """Resolve one route to a canonical destination key, falling back to its saved key."""
    if not isinstance(route, Mapping) or not route.get("id"):
        raise ValueError("APPLICATION_ROUTE_INVALID")
    identity = _qualified_ats_identity(route)
    if identity is not None:
        return _ats_destination_key(identity)
    if str(route.get("authority") or "").upper() == "VERIFIED_EMPLOYER":
        company_id = route.get("company_id")
        canonical = canonical_application_url(route.get("url"))
        if (isinstance(company_id, str) and company_id.strip()
                and len(company_id) <= 128
                and isinstance(canonical, str) and canonical
                and len(canonical) <= 2000):
            return "employer:" + json.dumps(
                [company_id, canonical], separators=(",", ":"), ensure_ascii=True,
            )
    return route_underlying_key(route)


def _url_match_keys(value):
    canonical = canonical_application_url(value)
    if not canonical:
        return set()
    parsed = urlsplit(canonical)
    return {
        canonical,
        parsed._replace(query="", fragment="").geturl(),
    }


def _destination_label(option):
    for alias in [option["preferred_route"], *option["aliases"]]:
        identity = _qualified_ats_identity(alias)
        if identity is not None:
            label = (
                f"{identity['provider']} · {identity['tenant']} · "
                f"{identity['requisition']}"
            )
            if identity.get("host"):
                label += f" ({identity['host']})"
            return {
                "kind": "VERIFIED_ATS",
                "company_id": identity["company_id"],
                "provider": identity["provider"],
                "tenant": identity["tenant"],
                "requisition": identity["requisition"],
                **({"host": identity["host"]} if identity.get("host") else {}),
                "label": label,
            }
    preferred = option["preferred_route"]
    authority = preferred.get("authority") or route_authority(preferred)
    if authority == "VERIFIED_EMPLOYER":
        host = (urlsplit(str(preferred.get("url") or "")).hostname or "").casefold()
        return {
            "kind": "VERIFIED_EMPLOYER",
            "company_id": preferred.get("company_id"),
            "host": host or None,
            "label": host or "verified employer site",
        }
    return {
        "kind": "ROUTE_KEY",
        "authority": authority,
        "label": option["underlying_key"],
    }


def application_destination_explanation(routes, postings):
    """Explain how source listings resolve to one or more application destinations."""
    options = distinct_route_options(routes)
    postings = list(postings or [])
    providers = sorted({
        str(alias.get("provider") or "").casefold()
        for option in options for alias in option["aliases"]
        if alias.get("provider")
    })
    url_index = {}
    for option_index, option in enumerate(options):
        for alias in option["aliases"]:
            keys = _url_match_keys(alias.get("url"))
            raw_url = alias.get("url")
            for provider in providers:
                try:
                    normalized = normalize_application_route(provider, raw_url)
                except (TypeError, ValueError):
                    normalized = None
                if isinstance(normalized, Mapping):
                    keys |= _url_match_keys(normalized.get("url"))
            for key in keys:
                url_index.setdefault(key, set()).add(option_index)

    posting_ids_by_option = {index: [] for index in range(len(options))}
    listings = []
    unmatched = 0
    for posting in postings:
        raw_url = posting.get("application_url")
        keys = _url_match_keys(raw_url)
        for provider in providers:
            try:
                normalized = normalize_application_route(provider, raw_url)
            except (TypeError, ValueError):
                normalized = None
            if isinstance(normalized, Mapping):
                keys |= _url_match_keys(normalized.get("url"))
        matches = set()
        for key in keys:
            matches |= url_index.get(key, set())
        matched_indexes = sorted(matches)
        if not matched_indexes:
            unmatched += 1
            destination_key = None
            destination_keys = []
            reason = "UNMATCHED_SOURCE_RECORD"
        else:
            destination_keys = sorted({
                options[option_index]["underlying_key"]
                for option_index in matched_indexes
            })
            destination_key = destination_keys[0] if len(destination_keys) == 1 else None
            reason = "MATCHED_SAVED_ROUTE_URL"
            posting_id = posting.get("id") or posting.get("posting_id")
            if isinstance(posting_id, str) and posting_id:
                for option_index in matched_indexes:
                    posting_ids_by_option[option_index].append(posting_id)
        listings.append({
            "posting_id": posting.get("id") or posting.get("posting_id"),
            "source": posting.get("source"),
            "source_job_id": posting.get("source_job_id"),
            "source_url": posting.get("source_url"),
            "application_url": raw_url,
            "destination_key": destination_key,
            "destination_keys": destination_keys,
            "reason": reason,
        })

    destinations = []
    for index, option in enumerate(options):
        destination = _destination_label(option)
        posting_ids = sorted(posting_ids_by_option[index])
        if destination["kind"] == "VERIFIED_ATS":
            basis = "verified ATS identity (provider, tenant and requisition)"
        elif destination["kind"] == "VERIFIED_EMPLOYER":
            basis = "verified employer host"
        else:
            basis = "saved route identity"
        destinations.append({
            "destination_key": option["underlying_key"],
            "destination": destination,
            "route_ids": sorted(str(alias["id"]) for alias in option["aliases"]),
            "route_providers": sorted({
                str(alias.get("provider") or "") for alias in option["aliases"]
            }),
            "route_authorities": sorted({
                str(alias.get("authority") or route_authority(alias))
                for alias in option["aliases"]
            }),
            "source_listing_count": len(posting_ids),
            "source_posting_ids": posting_ids,
            "resolution_basis": basis,
            "explanation": (
                f"{len(posting_ids)} source listing(s) resolve to this destination via {basis}."
            ),
        })

    destination_count = len(destinations)
    source_listing_count = len(listings)
    if destination_count == 0:
        summary = "No application destination could be resolved from the saved routes."
    elif destination_count == 1:
        label = destinations[0]["destination"]["label"]
        summary = (
            f"{source_listing_count} source listing(s) resolved to 1 application destination "
            f"({label}); preparation records one application bound to that destination."
        )
    else:
        summary = (
            f"{source_listing_count} source listing(s) resolved to {destination_count} distinct "
            "application destinations; preparation records one application bound to the selected "
            "route, with one route choice per selected destination option."
        )
    if unmatched:
        summary += (
            f" {unmatched} source listing(s) could not be matched to a saved route and are not "
            "counted toward a destination."
        )
    return {
        "schema_version": 1,
        "destination_count": destination_count,
        "source_listing_count": source_listing_count,
        "unmatched_source_listing_count": unmatched,
        "destinations": destinations,
        "source_listings": listings,
        "explanation": summary,
    }


def application_route_explanation(routes, postings, route_choices, selected_route_id):
    """Explain one persisted application using its route choices and bound route."""
    base = application_destination_explanation(routes, postings)
    choices = []
    for choice in route_choices or []:
        if not isinstance(choice, Mapping):
            continue
        entry = {
            "route_id": choice.get("route_id"),
            "underlying_key": choice.get("underlying_key"),
            "requested_mode": choice.get("requested_mode"),
            "state": choice.get("state"),
        }
        choices.append(entry)
    modes = sorted({
        str(choice["requested_mode"]) for choice in choices
        if isinstance(choice.get("requested_mode"), str) and choice["requested_mode"]
    })
    selected_route_id = (
        selected_route_id if isinstance(selected_route_id, str) and selected_route_id else None
    )
    choices_by_destination = {}
    for choice in choices:
        for index, destination in enumerate(base["destinations"]):
            if (choice.get("underlying_key") == destination["destination_key"]
                    or choice.get("route_id") in destination["route_ids"]):
                choices_by_destination.setdefault(index, []).append(choice)
                break

    selected_indexes = []
    for index, destination in enumerate(base["destinations"]):
        destination_choices = choices_by_destination.get(index, [])
        selected = bool(selected_route_id) and (
            selected_route_id in destination["route_ids"]
            or any(choice.get("route_id") == selected_route_id
                   for choice in destination_choices)
        )
        if selected:
            selected_indexes.append(index)
        destination["persisted_route_choice_count"] = len(destination_choices)
        destination["persisted_route_choices"] = destination_choices
        destination["selected_for_application"] = selected
        destination["primary_for_application"] = selected
        destination["explanation"] = (
            f"{destination['source_listing_count']} source listing(s) resolve to this "
            f"destination via {destination['resolution_basis']}; "
            f"{len(destination_choices)} persisted route choice(s) map to this destination."
        )

    primary_destination_key = (
        base["destinations"][selected_indexes[0]]["destination_key"]
        if len(selected_indexes) == 1 else None
    )
    if len(selected_indexes) == 1:
        destination = base["destinations"][selected_indexes[0]]
        mode_suffix = f" in {modes[0]} mode" if len(modes) == 1 else ""
        if base["destination_count"] == 1:
            summary = (
                f"{base['source_listing_count']} source listing(s) resolved to 1 application "
                f"destination ({destination['destination']['label']}); the persisted "
                f"application is bound to the selected route "
                f"({destination['destination']['label']}) with {len(choices)} persisted route "
                f"choice(s){mode_suffix}."
            )
        else:
            summary = (
                f"{base['source_listing_count']} source listing(s) resolved to "
                f"{base['destination_count']} distinct application destinations; the persisted "
                f"application is bound to the selected route "
                f"({destination['destination']['label']}) with {len(choices)} persisted route "
                f"choice(s){mode_suffix}."
            )
    elif len(selected_indexes) > 1:
        summary = (
            "The selected application route maps to more than one resolved destination; "
            "no primary destination claim is made."
        )
    else:
        summary = (
            "The persisted application route is not present in the current resolved "
            "destinations; no primary destination claim is made."
        )
    if base["unmatched_source_listing_count"]:
        summary += (
            f" {base['unmatched_source_listing_count']} source listing(s) could not be "
            "matched to a saved route and are not counted toward a destination."
        )
    return {
        **base,
        "explanation_scope": "PERSISTED_APPLICATION_ROUTE_CHOICES",
        "application_count": 1,
        "route_choice_count": len(choices),
        "route_choices": choices,
        "requested_modes": modes,
        "requested_mode": modes[0] if len(modes) == 1 else None,
        "selected_route_id": selected_route_id,
        "selected_route_known": len(selected_indexes) == 1,
        "primary_destination_key": primary_destination_key,
        "explanation": summary,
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
