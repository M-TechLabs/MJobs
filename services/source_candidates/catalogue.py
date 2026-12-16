"""Passive, profile-scoped catalogue for user-supplied job source links."""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy import case, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert


class SourceCandidateConflict(ValueError):
    """A review request identifier was reused with different content."""


def _insert_observation_once(connection, values: dict) -> bool:
    insert = {"postgresql": postgres_insert, "sqlite": sqlite_insert}.get(
        connection.dialect.name)
    if insert is None:
        raise ValueError("Unsupported persistence backend")
    result = connection.execute(
        insert(m.source_candidate_observations).values(**values).on_conflict_do_nothing(
            index_elements=[m.source_candidate_observations.c.id]))
    return result.rowcount == 1


def _matches_observation(previous, expected) -> bool:
    actual = (previous["candidate_id"], previous["profile_id"], previous["job_id"],
              previous["posting_id"], previous["application_id"], previous["discovery_origin"],
              previous["origin_attribution"], previous["source_url"],
              previous["application_url"], previous["observed_hops"],
              previous["capture_method"], previous["evidence_status"])
    # The FK uses SET NULL to preserve observations if a posting is deleted.
    # A versioned supported-capture key distinguishes that severed historical
    # link from legacy captures that never recorded a posting ID.
    if (actual[3] is None and expected[3] is not None
            and previous["capture_method"] == "SUPPORTED_COLLECTION"):
        actual = (*actual[:3], expected[3], *actual[4:])
    return actual == expected


def _integration_issue_status(issue: int | None) -> str:
    return "USER_SUPPLIED_UNVERIFIED" if issue is not None else "NOT_LINKED"


def _require_integration_observation(connection, candidate, observation_id: str | None):
    """Require successful evidence tied to this candidate's exact feed tenant."""
    if not isinstance(observation_id, str) or not observation_id.strip():
        raise ValueError("SOURCE_CANDIDATE_INTEGRATION_EVIDENCE_REQUIRED")
    quality = m.source_quality_observations
    evidence = connection.execute(select(quality).where(
        quality.c.id == observation_id,
    )).mappings().one_or_none()
    if (evidence is None or not evidence["succeeded"] or evidence["available"] is not True
            or evidence["error_code"] is not None):
        raise ValueError("SOURCE_CANDIDATE_INTEGRATION_EVIDENCE_INVALID")

    if evidence["configured_source_id"]:
        source_id = evidence["configured_source_id"]
        source = connection.execute(select(
            m.job_sources.c.provider, m.job_sources.c.tenant,
        ).where(m.job_sources.c.id == source_id)).mappings().one_or_none()
        company_id = None
    elif evidence["company_source_id"]:
        source_id = evidence["company_source_id"]
        source = connection.execute(select(
            m.company_sources.c.provider, m.company_sources.c.tenant,
            m.company_sources.c.company_id,
        ).where(m.company_sources.c.id == source_id)).mappings().one_or_none()
        company_id = source["company_id"] if source is not None else None
    else:
        source = None
        source_id = None
        company_id = None
    if source is None or not source_id:
        raise ValueError("SOURCE_CANDIDATE_INTEGRATION_EVIDENCE_INVALID")

    # A hostname alone cannot bind multi-tenant collector evidence. Require a
    # profile-scoped supported-capture row for the candidate's destination,
    # with its job provenance carrying this exact source ID, provider and tenant.
    candidate_observations = connection.execute(select(
        m.source_candidate_observations.c.job_id,
        m.source_candidate_observations.c.source_url,
        m.source_candidate_observations.c.application_url,
    ).where(
        m.source_candidate_observations.c.candidate_id == candidate["id"],
        m.source_candidate_observations.c.profile_id == candidate["profile_id"],
        m.source_candidate_observations.c.capture_method == "SUPPORTED_COLLECTION",
    )).mappings().all()
    for captured in candidate_observations:
        if (not captured["job_id"]
                or captured["source_url"] != evidence["source_endpoint"]
                or _domain(captured["application_url"]) != candidate["domain"]):
            continue
        job = connection.execute(select(
            m.jobs.c.company_id, m.jobs.c.attributes,
        ).where(m.jobs.c.id == captured["job_id"])).mappings().one_or_none()
        attributes = (job or {}).get("attributes")
        if (not isinstance(attributes, dict)
                or attributes.get("source_id") != source_id
                or attributes.get("provider") != source["provider"]
                or attributes.get("tenant") != source["tenant"]
                or (company_id is not None and job["company_id"] != company_id)):
            continue
        return evidence
    raise ValueError("SOURCE_CANDIDATE_INTEGRATION_SCOPE_MISMATCH")


def _safe_url(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return None
        host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        port = parsed.port
    except (UnicodeError, ValueError):
        return None
    if not host or (port is not None and not 1 <= port <= 65535):
        return None
    netloc = host if port is None else f"{host}:{port}"
    original_segments = parsed.path.split("/")
    segments = original_segments.copy()
    sensitive_segments = {
        "token", "session", "auth", "password", "secret", "credential",
        "access_key", "api_key", "access_token", "refresh_token",
        "authorization", "bearer", "cookie", "csrf", "xsrf", "jwt",
    }
    for index, segment in enumerate(original_segments):
        # Decode only to classify an opaque path segment; preserve safe original
        # encoding so existing job routes do not silently change identity.
        decoded = segment
        for _ in range(8):
            further = unquote(decoded)
            if further == decoded:
                break
            decoded = further
        ambiguous = (
            "/" in decoded or "\\" in decoded
            or "?" in decoded or "#" in decoded
            or any(ord(char) < 32 or ord(char) == 127 for char in decoded)
            or re.search(r"%[0-9a-fA-F]{2}", decoded) is not None
        )
        if ambiguous:
            # Encoded separators or excessive nested escapes could hide a
            # sensitive marker and its value. Fail closed for adjacent values.
            segments[index] = "[REDACTED]"
            if index + 1 < len(segments):
                segments[index + 1] = "[REDACTED]"
            continue
        normalized = decoded.casefold().replace("-", "_")
        parts = normalized.split(";")
        sensitive = any(
            re.split(r"[=:]", part, maxsplit=1)[0] in sensitive_segments
            for part in parts
        )
        if sensitive:
            if len(parts) != 1 or normalized not in sensitive_segments:
                segments[index] = "[REDACTED]"
            if index + 1 < len(segments):
                segments[index + 1] = "[REDACTED]"
    path = "/".join(segments)[:1500]
    return urlunsplit((parsed.scheme.casefold(), netloc, path, "", ""))[:2000]


def _domain(value: str | None) -> str | None:
    safe = _safe_url(value)
    if not safe:
        return None
    host = urlsplit(safe).hostname
    return host[4:] if host and host.startswith("www.") else host


def _public_hop(value: object) -> str | dict[str, str] | None:
    if isinstance(value, str):
        return _safe_url(value)
    if (isinstance(value, dict) and len(value) == 1
            and type(value.get("state")) is str
            and value.get("state") == "UNKNOWN"):
        return {"state": "UNKNOWN"}
    return None


def _project_observation_readback(observation: dict) -> dict:
    projected = dict(observation)
    for key in ("source_url", "application_url"):
        value = projected.get(key)
        projected[key] = _safe_url(value) if isinstance(value, str) else None
    hops = projected.get("observed_hops")
    projected["observed_hops"] = [
        safe_hop for value in (hops if isinstance(hops, list) else [])
        if (safe_hop := _public_hop(value)) is not None
    ]
    return projected


def _project_review_readback(review: dict) -> dict:
    projected = dict(review)
    reference = projected.get("api_feed_evidence_reference")
    projected["api_feed_evidence_reference"] = (
        _safe_url(reference) if isinstance(reference, str) else None)
    return projected


def _project_candidate_readback(candidate: dict) -> dict:
    """Return a public read projection without rewriting stored evidence."""
    projected = dict(candidate)
    projected["observations"] = [
        _project_observation_readback(row)
        for row in candidate.get("observations") or []
    ]
    projected["review_history"] = [
        _project_review_readback(row)
        for row in candidate.get("review_history") or []
    ]
    return projected


def _origin(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized[:253] or None


def record_capture(connection, *, profile_id: str | None, request_id: str,
                   job_id: str | None, posting_id: str | None = None,
                   application_id: str | None,
                   discovery_origin: str | None, source_url: str | None,
                   application_url: str | None, observed_hops=None,
                   capture_method: str, origin_attribution: str | None = None,
                   evidence_status: str | None = None):
    """Record one sanitized provenance observation without opening any URL."""
    if not profile_id:
        return None
    if posting_id is not None:
        if (not isinstance(posting_id, str) or not posting_id
                or not isinstance(job_id, str) or not job_id):
            raise ValueError("SOURCE_CANDIDATE_POSTING_BINDING_INVALID")
        posting = connection.execute(select(
            m.postings.c.job_id, m.postings.c.source_url,
            m.postings.c.application_url,
        ).where(m.postings.c.id == posting_id)).mappings().one_or_none()
        if posting is None or posting["job_id"] != job_id:
            raise ValueError("SOURCE_CANDIDATE_POSTING_BINDING_INVALID")
    safe_source = _safe_url(source_url)
    safe_application = _safe_url(application_url)
    if posting_id is not None and (
            _safe_url(posting["source_url"]) != safe_source
            or _safe_url(posting["application_url"]) != safe_application):
        raise ValueError("SOURCE_CANDIDATE_POSTING_BINDING_INVALID")
    candidate_url = safe_application or safe_source
    domain = _domain(candidate_url)
    if not domain:
        return None
    timestamp = now()
    candidate_id = identity("source-candidate", profile_id, domain)
    if capture_method not in {"MANUAL_CAPTURE", "EXTERNAL_APPLICATION", "SUPPORTED_COLLECTION"}:
        raise ValueError("SOURCE_CANDIDATE_CAPTURE_METHOD_INVALID")
    capture_key = f"{capture_method}:{request_id}"
    observation_id = identity("source-candidate-observation", profile_id, capture_key)
    origin = _origin(discovery_origin)
    hops = []
    hops_input = observed_hops if isinstance(observed_hops, (list, tuple)) else []
    for item in hops_input:
        if isinstance(item, str) and len(hops) < 20:
            hops.append(_safe_url(item) or {"state": "UNKNOWN"})
    if not hops:
        hops = [{"state": "UNKNOWN"}]
    attribution = origin_attribution or ("USER_REPORTED" if origin else "UNKNOWN")
    status = evidence_status or (
        "USER_REPORTED" if origin or safe_source or safe_application else "UNKNOWN")
    if attribution not in {"USER_REPORTED", "UNKNOWN"} or status not in {
            "USER_REPORTED", "PARTIAL", "UNKNOWN"}:
        raise ValueError("SOURCE_CANDIDATE_EVIDENCE_STATUS_INVALID")

    expected = (candidate_id, profile_id, job_id, posting_id, application_id, origin,
                attribution, safe_source, safe_application, hops,
                capture_method, status)
    previous = connection.execute(select(m.source_candidate_observations).where(
        m.source_candidate_observations.c.id == observation_id
    )).mappings().one_or_none()
    if previous is not None:
        if not _matches_observation(previous, expected):
            raise SourceCandidateConflict(
                "Source candidate capture identifier was reused for different provenance")
        return candidate_id

    upsert(connection, m.source_candidates, {
        "id": candidate_id, "profile_id": profile_id, "domain": domain,
        "display_name": domain, "site_type": "UNKNOWN", "state": "NEEDS_REVIEW",
        "first_seen_at": timestamp, "last_seen_at": timestamp,
        "collection_enabled": False, "review_reason": None, "integration_issue": None,
    })
    observation = {
        "id": observation_id, "candidate_id": candidate_id, "profile_id": profile_id,
        "capture_key": capture_key, "job_id": job_id, "posting_id": posting_id,
        "application_id": application_id,
        "discovery_origin": origin,
        "origin_attribution": attribution,
        "source_url": safe_source, "application_url": safe_application,
        "observed_hops": hops, "capture_method": capture_method,
        "evidence_status": status,
        "observed_at": timestamp,
    }
    if not _insert_observation_once(connection, observation):
        previous = connection.execute(select(m.source_candidate_observations).where(
            m.source_candidate_observations.c.id == observation_id
        )).mappings().one_or_none()
        if previous is None or not _matches_observation(previous, expected):
            raise SourceCandidateConflict(
                "Source candidate capture identifier was reused for different provenance")
        return candidate_id

    candidate = m.source_candidates.c
    connection.execute(update(m.source_candidates).where(
        candidate.id == candidate_id,
        candidate.profile_id == profile_id,
    ).values(
        first_seen_at=case(
            (candidate.first_seen_at > timestamp, timestamp),
            else_=candidate.first_seen_at,
        ),
        last_seen_at=case(
            (candidate.last_seen_at < timestamp, timestamp),
            else_=candidate.last_seen_at,
        ),
    ))
    return candidate_id


def record_supported_collection(connection, *, profile_id: str, request_id: str,
                                job_id: str, posting_id: str | None = None, source_url: str,
                                application_url: str):
    """Record feed-observed third-party destinations without claiming redirects or attribution."""
    safe_source = _safe_url(source_url)
    safe_application = _safe_url(application_url)
    if (not safe_source or not safe_application
            or _domain(safe_source) == _domain(safe_application)):
        return None
    return record_capture(
        connection, profile_id=profile_id, request_id=request_id, job_id=job_id,
        posting_id=posting_id,
        application_id=None, discovery_origin=None, source_url=safe_source,
        application_url=safe_application, observed_hops=[{"state": "UNKNOWN"}],
        capture_method="SUPPORTED_COLLECTION", origin_attribution="UNKNOWN",
        evidence_status="PARTIAL",
    )


def list_candidates(store, profile_id: str):
    store.profile(profile_id)
    with store.engine.connect() as connection:
        candidates = [dict(row) for row in connection.execute(
            select(m.source_candidates).where(
                m.source_candidates.c.profile_id == profile_id
            ).order_by(m.source_candidates.c.last_seen_at.desc(),
                       m.source_candidates.c.domain)
        ).mappings()]
        for candidate in candidates:
            candidate["integration_issue_status"] = _integration_issue_status(
                candidate["integration_issue"])
            observations = [dict(row) for row in connection.execute(
                select(m.source_candidate_observations).where(
                    m.source_candidate_observations.c.candidate_id == candidate["id"],
                    m.source_candidate_observations.c.profile_id == profile_id,
                ).order_by(m.source_candidate_observations.c.observed_at,
                           m.source_candidate_observations.c.id)
            ).mappings()]
            candidate["observations"] = observations
            candidate["review_history"] = [dict(row) for row in connection.execute(
                select(m.source_candidate_reviews).where(
                    m.source_candidate_reviews.c.candidate_id == candidate["id"],
                    m.source_candidate_reviews.c.profile_id == profile_id,
                ).order_by(m.source_candidate_reviews.c.reviewed_at,
                           m.source_candidate_reviews.c.id)
            ).mappings()]
            for review in candidate["review_history"]:
                review["integration_issue_status"] = _integration_issue_status(
                    review["integration_issue"])
        observations = [observation for candidate in candidates
                        for observation in candidate["observations"]]
        job_ids = {observation["job_id"] for observation in observations
                   if observation["job_id"]}
        application_ids = {observation["application_id"] for observation in observations
                           if observation["application_id"]}
        job_contexts = {}
        if job_ids:
            job_contexts = {
                row["id"]: dict(row) for row in connection.execute(
                    select(m.jobs.c.id, m.jobs.c.title,
                           m.companies.c.name.label("company"))
                    .select_from(m.jobs.join(
                        m.companies, m.companies.c.id == m.jobs.c.company_id))
                    .where(m.jobs.c.id.in_(job_ids))
                ).mappings()
            }
        application_contexts = {}
        if application_ids:
            application_contexts = {
                row["id"]: dict(row) for row in connection.execute(
                    select(m.applications.c.id, m.applications.c.state).where(
                        m.applications.c.id.in_(application_ids),
                        m.applications.c.profile_id == profile_id,
                    )
                ).mappings()
            }
        for observation in observations:
            observation["job_context"] = job_contexts.get(observation["job_id"])
            observation["application_context"] = application_contexts.get(
                observation["application_id"])
        return {"candidates": [
            _project_candidate_readback(candidate) for candidate in candidates
        ]}


def report_source_candidate(store, *, profile_id: str, request_id: str,
                           discovery_origin: str | None, source_url: str | None,
                           application_url: str | None, observed_hops=None):
    """Persist a user-reported source URL even when job/application metadata is unknown."""
    store.profile(profile_id)
    capture_method = "MANUAL_CAPTURE"
    capture_key = f"{capture_method}:{request_id}"
    observation_id = identity("source-candidate-observation", profile_id, capture_key)
    with store.engine.begin() as connection:
        existed = connection.execute(select(m.source_candidate_observations.c.id).where(
            m.source_candidate_observations.c.id == observation_id
        )).first() is not None
        candidate_id = record_capture(
            connection, profile_id=profile_id, request_id=request_id,
            job_id=None, application_id=None, discovery_origin=discovery_origin,
            source_url=source_url, application_url=application_url,
            observed_hops=observed_hops, capture_method=capture_method,
        )
        if candidate_id is None:
            raise ValueError("A valid HTTP or HTTPS source URL is required")
    candidate = next(row for row in list_candidates(store, profile_id)["candidates"]
                     if row["id"] == candidate_id)
    return {"candidate": candidate, "created": not existed}


def _review_note(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("SOURCE_CANDIDATE_REVIEW_INVALID")
    normalized = value.strip()
    if not normalized or len(normalized) > 1000:
        raise ValueError("SOURCE_CANDIDATE_REVIEW_INVALID")
    return normalized


def review_candidate(store, profile_id: str, candidate_id: str,
                     state: str, site_type: str, reason: str, request_id: str,
                     api_feed_evidence_status: str, api_feed_evidence_reference: str | None,
                     api_feed_evidence_note: str,
                     access_terms_note: str, capabilities_limits_note: str,
                     expected_value_maintenance_note: str,
                     integration_issue: int | None = None,
                     integration_observation_id: str | None = None):
    store.profile(profile_id)
    reason = _review_note(reason)
    request_id = request_id.strip()
    if (state not in {"NEEDS_REVIEW", "INTEGRATION_QUEUED", "INTEGRATED", "BLOCKED", "REJECTED"}
            or site_type not in {"JOB_BOARD", "EMPLOYER", "ATS", "UNKNOWN"}
            or api_feed_evidence_status not in {"PUBLIC_DOCUMENTED", "UNKNOWN", "BLOCKED"}
            or not request_id):
        raise ValueError("SOURCE_CANDIDATE_REVIEW_INVALID")
    if (integration_issue is not None
            and (type(integration_issue) is not int or not 1 <= integration_issue <= 2147483647)):
        raise ValueError("SOURCE_CANDIDATE_INTEGRATION_ISSUE_INVALID")
    if integration_issue is not None and state != "INTEGRATION_QUEUED":
        raise ValueError("SOURCE_CANDIDATE_INTEGRATION_ISSUE_REQUIRES_QUEUED_STATE")
    if integration_observation_id is not None and state != "INTEGRATED":
        raise ValueError("SOURCE_CANDIDATE_INTEGRATION_EVIDENCE_REQUIRES_INTEGRATED_STATE")
    api_feed_evidence_note = _review_note(api_feed_evidence_note)
    raw_reference = api_feed_evidence_reference
    api_feed_evidence_reference = _safe_url(raw_reference)
    if raw_reference and not api_feed_evidence_reference:
        raise ValueError("SOURCE_CANDIDATE_REVIEW_REFERENCE_INVALID")
    if api_feed_evidence_status == "PUBLIC_DOCUMENTED" and not api_feed_evidence_reference:
        raise ValueError("SOURCE_CANDIDATE_PUBLIC_EVIDENCE_REQUIRES_SAFE_REFERENCE")
    access_terms_note = _review_note(access_terms_note)
    capabilities_limits_note = _review_note(capabilities_limits_note)
    expected_value_maintenance_note = _review_note(
        expected_value_maintenance_note)
    event_id = identity("source-candidate-review", profile_id, candidate_id, request_id)
    with store.engine.begin() as connection:
        candidate = connection.execute(select(m.source_candidates).where(
            m.source_candidates.c.id == candidate_id,
            m.source_candidates.c.profile_id == profile_id,
        ).with_for_update()).mappings().one_or_none()
        if candidate is None:
            raise NoResultFound()
        previous = connection.execute(select(m.source_candidate_reviews).where(
            m.source_candidate_reviews.c.id == event_id)).mappings().one_or_none()
        if state == "INTEGRATED" and previous is None:
            if candidate["state"] != "INTEGRATION_QUEUED":
                raise ValueError("SOURCE_CANDIDATE_INTEGRATION_REQUIRES_QUEUED_STATE")
            _require_integration_observation(
                connection, candidate, integration_observation_id,
            )
        if previous is not None:
            if (previous["state"] != state or previous["site_type"] != site_type
                    or previous["reason"] != reason
                    or previous["api_feed_evidence_status"] != api_feed_evidence_status
                    or previous["api_feed_evidence_reference"] != api_feed_evidence_reference
                    or previous["api_feed_evidence_note"] != api_feed_evidence_note
                    or previous["access_terms_note"] != access_terms_note
                    or previous["capabilities_limits_note"] != capabilities_limits_note
                    or previous["expected_value_maintenance_note"] != expected_value_maintenance_note
                    or previous["integration_issue"] != integration_issue
                    or previous["integration_observation_id"] != integration_observation_id):
                raise SourceCandidateConflict("Source candidate review request was reused for different content")
        else:
            timestamp = now()
            connection.execute(m.source_candidate_reviews.insert().values(
                id=event_id, candidate_id=candidate_id, profile_id=profile_id,
                state=state, site_type=site_type, reason=reason,
                api_feed_evidence_status=api_feed_evidence_status,
                api_feed_evidence_reference=api_feed_evidence_reference,
                api_feed_evidence_note=api_feed_evidence_note,
                access_terms_note=access_terms_note,
                capabilities_limits_note=capabilities_limits_note,
                expected_value_maintenance_note=expected_value_maintenance_note,
                integration_issue=integration_issue,
                integration_observation_id=integration_observation_id,
                reviewed_at=timestamp,
            ))
            connection.execute(update(m.source_candidates).where(
                m.source_candidates.c.id == candidate_id,
                m.source_candidates.c.profile_id == profile_id,
            ).values(state=state, site_type=site_type, review_reason=reason,
                     integration_issue=(integration_issue
                                        if state == "INTEGRATION_QUEUED" else None),
                     integration_observation_id=(integration_observation_id
                                                 if state == "INTEGRATED" else None)))
    candidate = next(row for row in list_candidates(store, profile_id)["candidates"]
                     if row["id"] == candidate_id)
    return candidate
