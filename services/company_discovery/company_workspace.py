"""Read-only company workspace projection from persisted MJobs evidence."""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import base64
import binascii
import hashlib
import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import or_, select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from services.company_discovery.domains import (
    METHOD_PRIORITY,
    VERIFIED_METHODS,
    is_aggregator_domain,
    normalize_domain,
    resolve_persisted_company_domain,
)
from services.company_discovery.sources import list_company_source_view_page
from services.discovery.jobs_query_policy import JobsMembershipQuery, resolve_jobs_membership
from services.tracking.applications import list_application_tracking
from services.tracking.companies import read_company_tracking


_PROFILE_COMPANY_ACTIONS = ("COMPANY_DISCOVERED", "COMPANY_SOURCE_ENROLLED")
_SOURCE_HISTORY_ACTIONS = (
    "COMPANY_SOURCE_DISCOVERED", "COMPANY_FEED_IMPORT_COMPLETE",
    "COMPANY_SOURCE_REFRESHED", "COMPANY_SOURCE_REFRESH_FAILED",
    "COMPANY_SOURCE_MIGRATION_REVIEW", "COMPANY_SOURCE_MONITORING_REVIEWED",
)
_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,99}$")
_POSTING_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")
_MAX_JOBS = 100
_MAX_SOURCES = 100
_MAX_SOURCE_CURSOR_OFFSET = 1_000_000
_MAX_SOURCE_CURSOR_LENGTH = 512
_MAX_APPLICATIONS = 100
_MAX_NOTES = 100
_MAX_EVIDENCE = 200


class CompanyWorkspaceSourceCursorOutOfRange(Exception):
    """Raised when a source cursor points past currently available sources."""


def _source_cursor_scope(profile_id: str, company_id: str) -> str:
    payload = json.dumps(
        {"company_id": company_id, "profile_id": profile_id, "sort": "company_name,id"},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _encode_source_cursor(scope: str, offset: int) -> str:
    raw = json.dumps(
        {"v": 1, "scope": scope, "offset": offset},
        sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_source_cursor(cursor, expected_scope: str) -> int:
    if (not isinstance(cursor, str) or not cursor
            or len(cursor) > _MAX_SOURCE_CURSOR_LENGTH):
        raise ValueError("COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID")
    try:
        raw_bytes = cursor.encode("ascii")
        decoded = base64.b64decode(raw_bytes, altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(decoded).decode("ascii") != cursor:
            raise ValueError()
        payload = json.loads(decoded.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or set(payload) != {"v", "scope", "offset"}
            or type(payload["v"]) is not int
            or payload["v"] != 1
            or payload["scope"] != expected_scope
            or type(payload["offset"]) is not int
            or not 1 <= payload["offset"] <= _MAX_SOURCE_CURSOR_OFFSET
        ):
            raise ValueError()
        return payload["offset"]
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
        raise ValueError("COMPANY_WORKSPACE_SOURCE_CURSOR_INVALID") from None


def _code(value):
    return value[:100] if isinstance(value, str) and _CODE.fullmatch(value) else None


def _display_url(value):
    """Keep current identity in storage; expose only a bounded display URL."""
    try:
        parsed = urlsplit(str(value or "")[:2000])
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return None
        parsed.port
        return urlunsplit((parsed.scheme.casefold(), parsed.netloc, parsed.path or "/", "", ""))
    except (TypeError, ValueError):
        return None


def _quality_view(quality):
    """Preserve current metrics without spreading raw URL/evidence payloads."""
    result = {key: deepcopy(quality[key]) for key in (
        "components", "score", "coverage", "sample_counts", "weights", "window",
        "limitations", "source_id", "scope",
    ) if key in quality}
    result["source_endpoint"] = _display_url(quality.get("source_endpoint"))
    links = quality.get("link_verification") or {}
    projected = {key: deepcopy(links[key]) for key in (
        "sampled_count", "accepted_posting_count", "conclusive_sample_count",
        "accurate_sample_count", "unknown_sample_count", "scope",
    ) if key in links}
    projected["latest"] = [{
        **{key: row[key] for key in (
            "posting_id", "result", "reason", "observed_at", "response_status", "response_sha256",
        ) if key in row},
        "requested_url": _display_url(row.get("requested_url")),
        "final_url": _display_url(row.get("final_url")),
    } for row in links.get("latest", [])[:5] if isinstance(row, dict)]
    result["link_verification"] = projected
    return result


def _safe_json(value):
    try:
        json.dumps(value, allow_nan=False)
        return value
    except (TypeError, ValueError):
        return None


def _associated(connection, profile_id, profile_version, company_id):
    event = connection.execute(select(m.audit.c.id).where(
        m.audit.c.entity_id == profile_id,
        m.audit.c.action.in_(_PROFILE_COMPANY_ACTIONS),
        m.audit.c.payload["company_id"].as_string() == company_id,
    ).limit(1)).first()
    if event is not None:
        return True
    request = connection.execute(select(m.company_discovery_requests.c.id).where(
        m.company_discovery_requests.c.profile_id == profile_id,
        m.company_discovery_requests.c.company_id == company_id,
    ).limit(1)).first()
    if request is not None:
        return True
    application = connection.execute(select(m.applications.c.id).select_from(
        m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id)
    ).where(
        m.applications.c.profile_id == profile_id,
        m.jobs.c.company_id == company_id,
    ).limit(1)).first()
    if application is not None:
        return True
    match = connection.execute(select(m.matches.c.id).select_from(
        m.matches.join(m.jobs, m.jobs.c.id == m.matches.c.job_id)
    ).where(
        m.matches.c.profile_id == profile_id,
        m.matches.c.profile_version == profile_version,
        m.jobs.c.company_id == company_id,
    ).limit(1)).first()
    return match is not None


def _domains(connection, company_id):
    rows = connection.execute(select(m.company_domains).where(
        m.company_domains.c.company_id == company_id,
        m.company_domains.c.verified.is_(True),
        m.company_domains.c.verification_method.in_(VERIFIED_METHODS),
    ).order_by(m.company_domains.c.confidence.desc(), m.company_domains.c.domain,
               m.company_domains.c.id)).mappings()
    return [{
        "id": row["id"], "domain": row["domain"],
        "verification_method": row["verification_method"],
        "confidence": float(row["confidence"]),
        "first_seen_at": row["first_seen_at"],
        "last_verified_at": row["last_verified_at"],
    } for row in rows]


def _candidate_domains(connection, company_id):
    """Rank evidence-backed candidate tiers without granting verification.

    The caller has already proved this profile's ownership of the company.
    Verified methods stay in ``domains``; this distinct read-only field can
    surface lower-tier and legacy candidate rows but never writes or
    authorizes acquisition.
    """
    resolution = resolve_persisted_company_domain(
        None, company_id, connection=connection,
    )
    rows = connection.execute(select(m.company_domains).where(
        m.company_domains.c.company_id == company_id,
        m.company_domains.c.verification_method.notin_(VERIFIED_METHODS),
    )).mappings()
    candidates = [
        row for row in rows
        if row["verification_method"] in METHOD_PRIORITY
        and not row["verified"]
        and row["evidence"]
        and normalize_domain(row["domain"])
        and not is_aggregator_domain(row["domain"])
    ]
    candidates.sort(key=lambda row: (
        METHOD_PRIORITY[row["verification_method"]],
        -float(row["confidence"]),
        row["domain"],
        row["id"],
    ))
    selected = (
        (resolution.get("domain"), resolution.get("method"))
        if resolution["status"] in {"VERIFIED", "CANDIDATE"} else (None, None)
    )
    return [{
        "id": row["id"], "domain": row["domain"],
        "verification_method": row["verification_method"],
        "confidence": float(row["confidence"]),
        "first_seen_at": row["first_seen_at"],
        "last_verified_at": row["last_verified_at"],
        "verified": False,
        "selected": bool(selected[0] and row["domain"] == selected[0]
                         and row["verification_method"] == selected[1]),
    } for row in candidates]


def _snapshot_store(store, connection):
    """Borrow the owned snapshot for existing read-only tracking helpers."""
    return SimpleNamespace(
        profile=lambda profile_id: store.profile(profile_id, connection=connection),
        engine=SimpleNamespace(connect=lambda: nullcontext(connection)),
    )


def _source_health(sources):
    result = []
    for source in sources:
        monitor = source.get("monitoring") or {}
        events = source["provenance"]["events"]
        latest = events[0] if events else None
        failed = bool(latest and latest["action"] == "COMPANY_SOURCE_REFRESH_FAILED")
        if failed and source["last_success"]:
            try:
                failed = datetime.fromisoformat(latest["timestamp"].replace("Z", "+00:00")) > (
                    datetime.fromisoformat(source["last_success"].replace("Z", "+00:00")))
            except (TypeError, ValueError):
                failed = False
        if not source["enabled"]:
            status = "DISABLED"
        elif monitor.get("status"):
            # The current source view revalidates authority and operation state.
            # Historical failures must not obscure that effective monitor state.
            status = monitor["status"]
        elif source["status"] == "COMPANY_SOURCE_REVIEW_REQUIRED":
            status = source["status"]
        elif failed:
            status = "FAILED"
        else:
            status = "UNKNOWN"
        details = latest["details"] if latest else {}
        result.append({
            "source_id": source["id"], "status": status,
            "last_success": source["last_success"], "last_checked": source["last_checked"],
            "monitoring_status": monitor.get("status"),
            "last_attempt": monitor.get("last_attempt") or (latest["timestamp"] if latest else None),
            "next_check": source["next_check"],
            "error_code": _code(monitor.get("last_error")) or _code(details.get("error_code")),
            "monitoring": source["monitoring"], "quality": source["quality"],
        })
    return result


def _jobs(connection, store, profile_id, profile_version, company_id, evaluated_at):
    # This legacy endpoint is a company overview, with no saved-search input.
    # Retain its current-profile match restriction while applying the same
    # visibility and canonical rendering as the unfiltered current Jobs view.
    matched_ids = select(m.jobs.c.id).join(
        m.matches, m.matches.c.job_id == m.jobs.c.id,
    ).where(
        m.jobs.c.company_id == company_id,
        m.matches.c.profile_id == profile_id,
        m.matches.c.profile_version == profile_version,
    ).correlate(None)
    options = resolve_jobs_membership(
        store, profile_id, None, JobsMembershipQuery(), connection=connection, at=evaluated_at,
    )
    rows = store.jobs(
        profile_id=profile_id, job_ids=matched_ids, sort="score", limit=_MAX_JOBS,
        connection=connection, **options,
    )
    job_ids = [row["id"] for row in rows]
    posting_sources = {}
    if job_ids:
        links = m.postings.outerjoin(
            m.posting_value_candidates,
            m.posting_value_candidates.c.posting_id == m.postings.c.id,
        ).join(m.company_sources, or_(
            m.postings.c.source == ("company-feed:" + m.company_sources.c.id),
            m.posting_value_candidates.c.company_source_id == m.company_sources.c.id,
        ))
        for row in connection.execute(select(
            m.postings.c.job_id, m.company_sources.c.id.label("source_id"),
        ).select_from(links).where(
            m.postings.c.job_id.in_(job_ids),
            m.company_sources.c.company_id == company_id,
        )).mappings():
            posting_sources.setdefault(row["job_id"], set()).add(row["source_id"])
    return [{
        "id": row["id"], "title": row["title"], "location": row["location"],
        "remote_type": row["remote_type"], "profile_version": profile_version,
        "match": {
            "score": row["match_score"], "missing": _safe_json(row["missing"]) or [],
            "components": _safe_json(row["match_components"]) or {},
        },
        "source_ids": sorted(posting_sources.get(row["id"], set())),
    } for row in rows]


def _applications(connection, store, profile_id, profile_version, company_id):
    rows = list(connection.execute(select(
        m.applications.c.id, m.applications.c.job_id, m.applications.c.profile_version,
        m.applications.c.state, m.applications.c.target, m.applications.c.created_at,
        m.applications.c.submitted_at,
    ).select_from(m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id)).where(
        m.applications.c.profile_id == profile_id,
        m.jobs.c.company_id == company_id,
    ).order_by(m.applications.c.created_at.desc(), m.applications.c.id).limit(
        _MAX_APPLICATIONS)).mappings())
    tracking_by_id = list_application_tracking(
        _snapshot_store(store, connection), profile_id, [row["id"] for row in rows],
    )
    result = []
    for row in rows:
        tracking = tracking_by_id.get(row["id"], {})
        milestones = [{
            "status": item["status"], "attribution": item.get("attribution"),
            "timestamp": item["timestamp"], "sequence": item["sequence"],
        } for item in tracking.get("history", []) if item.get("type") == "status"]
        result.append({
            "id": row["id"], "job_id": row["job_id"],
            "profile_version": row["profile_version"], "state": row["state"],
            "target": row["target"], "created_at": row["created_at"],
            "submitted_at": row["submitted_at"], "milestones": milestones,
        })
    return result


def _evidence_origin(value):
    """Return the canonical origin used by structured discovery receipts."""
    try:
        parsed = urlsplit(str(value or ""))
        if (parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return None
        scheme = parsed.scheme.casefold()
        host = parsed.hostname.casefold().rstrip(".")
        if ":" in host:
            host = f"[{host}]"
        port = parsed.port
        netloc = host if port in (None, 80 if scheme == "http" else 443) else f"{host}:{port}"
        return urlunsplit((scheme, netloc, "", "", ""))
    except (TypeError, ValueError):
        return None


def _structured_observation_evidence(
        connection, profile_id, profile_version, company_id, company_name, source_ids):
    """Project only observations still bound to the current profile/source operation."""
    if not source_ids:
        return []
    source_scope = select(m.company_sources.c.id).where(
        m.company_sources.c.company_id == company_id)
    rows = connection.execute(select(
        m.audit.c.id, m.audit.c.payload, m.audit.c.timestamp,
    ).where(
        m.audit.c.entity_id == company_id,
        m.audit.c.action == "COMPANY_STRUCTURED_JOB_OBSERVED",
        m.audit.c.payload["profile_id"].as_string() == profile_id,
        m.audit.c.payload["profile_version"].as_string() == profile_version,
        m.audit.c.payload["company_source_id"].as_string().in_(source_scope),
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(_MAX_EVIDENCE)).mappings()
    candidates = []
    operation_ids = set()
    source_keys = set()
    for row in rows:
        payload = row["payload"] if isinstance(row["payload"], dict) else None
        if (payload is None or payload.get("kind") != "STRUCTURED_HIRING_ORGANIZATION"
                or payload.get("profile_id") != profile_id
                or payload.get("profile_version") != profile_version
                or payload.get("company_source_id") not in source_ids
                or not isinstance(payload.get("operation_id"), str)
                or not payload.get("operation_id")
                or type(payload.get("operation_attempt")) is not int
                or payload["operation_attempt"] < 1
                or not isinstance(payload.get("source_snapshot_sha256"), str)
                or not _SHA256.fullmatch(payload["source_snapshot_sha256"])
                or not isinstance(payload.get("origin"), str)
                or not _POSTING_ID.fullmatch(payload.get("posting_id", ""))
                or not isinstance(payload.get("hiring_organization_name"), str)
                or not payload["hiring_organization_name"].strip()
                or len(payload["hiring_organization_name"]) > 500):
            continue
        operation_ids.add(payload["operation_id"])
        source_keys.add(payload["company_source_id"])
        candidates.append((row, payload))

    operations = {row["id"]: row for row in connection.execute(select(
        m.operations.c.id, m.operations.c.kind, m.operations.c.entity_id,
        m.operations.c.params, m.operations.c.attempt_count, m.operations.c.state,
        m.operations.c.error, m.operations.c.completed_at, m.operations.c.cancel_requested,
    ).where(m.operations.c.id.in_(operation_ids))).mappings()} if operation_ids else {}
    sources = {row["id"]: row for row in connection.execute(select(
        m.company_sources,
    ).where(
        m.company_sources.c.id.in_(source_keys), m.company_sources.c.company_id == company_id,
    )).mappings()} if source_keys else {}
    monitoring = {row["source_id"]: row for row in connection.execute(select(
        m.company_source_monitoring,
    ).where(m.company_source_monitoring.c.source_id.in_(source_keys))).mappings()} if source_keys else {}
    from services.normalization.jobs import normalize_company_name
    from services.company_discovery.monitoring import (
        _instant as monitor_instant,
        _snapshot as monitor_source_snapshot,
        source_version,
    )
    expected_company = normalize_company_name(company_name)

    result = []
    for row, payload in candidates:
        operation = operations.get(payload["operation_id"])
        source_id = payload["company_source_id"]
        source = sources.get(source_id)
        monitor = monitoring.get(source_id)
        params = operation["params"] if operation and isinstance(operation["params"], dict) else {}
        if (operation is None or operation["kind"] != "COMPANY_DISCOVER"
                or operation["entity_id"] != company_id
                or operation["state"] != "COMPLETED"
                or operation["error"] is not None
                or not operation["completed_at"]
                or operation["cancel_requested"] is not False
                or operation["attempt_count"] != payload["operation_attempt"]
                or params.get("profile_id") != profile_id
                or params.get("monitoring_source_id") != source_id
                or type(params.get("monitoring_revision")) is not int
                or source is None or source["collection_strategy"] != "PUBLIC_HTML"
                or not isinstance(params.get("monitoring_snapshot"), dict)
                or monitor is None or monitor["enabled"] is not True
                or monitor["rediscovery_operation_id"] != payload["operation_id"]
                or monitor["revision"] != params.get("monitoring_revision")
                or monitor["source_snapshot"] != monitor_source_snapshot(source)
                or params["monitoring_snapshot"] != monitor_source_snapshot(source)
                or payload["origin"] != _evidence_origin(source["career_url"])
                or payload["origin"] != _evidence_origin(payload["origin"])
                or not payload["origin"].startswith("https://")
                or not expected_company
                or normalize_company_name(payload["hiring_organization_name"]) != expected_company):
            continue
        try:
            observed_at = monitor_instant(row["timestamp"])
            completed_at = monitor_instant(operation["completed_at"])
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue
        if observed_at > completed_at:
            continue
        observed_url = payload.get("hiring_organization_url")
        if observed_url is not None and (
                not isinstance(observed_url, str)
                or _evidence_origin(observed_url) != payload["origin"]
                or _display_url(observed_url) is None):
            continue
        date_posted = payload.get("date_posted")
        if date_posted is not None:
            if not isinstance(date_posted, str) or not date_posted or len(date_posted) > 100:
                continue
            try:
                datetime.fromisoformat(date_posted.replace("Z", "+00:00"))
            except ValueError:
                continue
        item = {
            "id": row["id"], "kind": "COMPANY_STRUCTURED_JOB_OBSERVED",
            "timestamp": row["timestamp"], "source_id": source_id,
            "operation_id": payload["operation_id"],
            "page_sha256": payload["source_snapshot_sha256"],
            "source_version": source_version(source),
            "origin": payload["origin"], "posting_id": payload["posting_id"],
            "hiring_organization_name": " ".join(payload["hiring_organization_name"].split()),
        }
        if observed_url is not None:
            item["hiring_organization_url"] = _display_url(observed_url)
        if date_posted is not None:
            item["date_posted"] = date_posted
        result.append(item)
    return result


def _discovery_evidence(connection, profile_id, profile_version, company_id, company_name, source_ids):
    result = []
    profile_rows = connection.execute(select(
        m.audit.c.id, m.audit.c.action, m.audit.c.payload, m.audit.c.timestamp,
    ).where(
        m.audit.c.entity_id == profile_id,
        m.audit.c.action.in_(_PROFILE_COMPANY_ACTIONS),
        m.audit.c.payload["company_id"].as_string() == company_id,
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(_MAX_EVIDENCE)).mappings()
    for row in profile_rows:
        payload = row["payload"] if isinstance(row["payload"], dict) else {}
        result.append({
            "id": row["id"], "kind": row["action"], "timestamp": row["timestamp"],
            "source_id": (payload.get("company_source_id")
                          if isinstance(payload.get("company_source_id"), str)
                          and payload.get("company_source_id") in source_ids else None),
            "state": None, "revision": None, "reason_codes": [], "error_code": None,
        })

    if source_ids:
        source_key = m.audit.c.payload["company_source_id"].as_string()
        source_scope = select(m.company_sources.c.id).where(
            m.company_sources.c.company_id == company_id)
        source_rows = connection.execute(select(
            m.audit.c.id, source_key.label("source_id"), m.audit.c.action,
            m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            source_key.in_(source_scope),
            m.audit.c.action.in_(_SOURCE_HISTORY_ACTIONS),
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(_MAX_EVIDENCE)).mappings()
        for row in source_rows:
            payload = row["payload"] if isinstance(row["payload"], dict) else {}
            result.append({
                "id": row["id"], "kind": row["action"], "timestamp": row["timestamp"],
                "source_id": row["source_id"], "state": _code(payload.get("status")),
                "revision": None, "reason_codes": [],
                "error_code": _code(payload.get("error_code")),
            })

    requests = connection.execute(select(
        m.company_discovery_requests.c.id, m.company_discovery_requests.c.company_source_id,
        m.company_discovery_requests.c.reasons, m.company_discovery_requests.c.created_at,
        m.company_discovery_requests.c.last_seen_at, m.company_discovery_requests.c.state,
        m.company_discovery_requests.c.revision,
    ).where(
        m.company_discovery_requests.c.company_id == company_id,
        m.company_discovery_requests.c.profile_id == profile_id,
    ).order_by(m.company_discovery_requests.c.last_seen_at.desc(),
               m.company_discovery_requests.c.id).limit(_MAX_EVIDENCE)).mappings()
    for row in requests:
        reasons = row["reasons"] if isinstance(row["reasons"], list) else []
        reason_codes = sorted({code for value in reasons if (code := _code(value))})[:20]
        result.append({
            "id": row["id"], "kind": "COMPANY_DISCOVERY_REQUEST",
            "timestamp": row["last_seen_at"] or row["created_at"],
            "source_id": row["company_source_id"] if row["company_source_id"] in source_ids else None,
            "state": row["state"], "revision": row["revision"],
            "reason_codes": reason_codes, "error_code": None,
        })
    result.extend(_structured_observation_evidence(
        connection, profile_id, profile_version, company_id, company_name, source_ids,
    ))
    result.sort(key=lambda item: (str(item["timestamp"] or ""), item["id"]), reverse=True)
    return result[:_MAX_EVIDENCE]


def _notes(connection, store, profile_id, company_id):
    # Workspace association also accepts owned applications/current matches.
    # That broader read scope must not confer the enrollment required by notes.
    try:
        tracking = read_company_tracking(
            _snapshot_store(store, connection), profile_id, company_id,
        )
    except LookupError:
        return []
    return tracking["notes"][:_MAX_NOTES]


def build_company_workspace(
    store, profile_id: str, company_id: str, *,
    source_limit: int = _MAX_SOURCES, source_cursor: str | None = None,
) -> dict:
    """Project current persisted evidence in one snapshot without fetching or writing.

    Collections retain the archived overview limits. The company source listing
    is cursor-paginated up to 100 rows per page in deterministic (company name,
    source id) order; other collections retain their fixed bounds. This is not
    saved snapshot history and does not create, refresh or restore company
    evidence. Its digest identifies the evaluated projection, including the
    displayed source page and time-dependent source quality; it is not a
    database version or a mutation replay token.
    """
    if (not isinstance(company_id, str) or not company_id or company_id != company_id.strip()
            or len(company_id) > 128):
        raise ValueError("COMPANY_WORKSPACE_COMPANY_ID_INVALID")
    if (isinstance(source_limit, bool) or not isinstance(source_limit, int)
            or not 1 <= source_limit <= _MAX_SOURCES):
        raise ValueError("COMPANY_WORKSPACE_SOURCE_LIMIT_INVALID")
    source_scope = _source_cursor_scope(profile_id, company_id)
    source_offset = (
        0 if source_cursor is None
        else _decode_source_cursor(source_cursor, source_scope)
    )
    evaluated_at = datetime.now(timezone.utc)
    with store.read_snapshot() as connection:
        profile = store.profile(profile_id, connection=connection)
        profile_version = profile["version"]
        company_row = connection.execute(select(
            m.companies.c.id, m.companies.c.name,
        ).where(m.companies.c.id == company_id)).mappings().one_or_none()
        if company_row is None or not _associated(
                connection, profile_id, profile_version, company_id):
            raise NoResultFound("Company workspace is not associated with this profile")
        company = {"id": company_row["id"], "name": company_row["name"]}
        domains = _domains(connection, company_id)
        candidate_domains = _candidate_domains(connection, company_id)
        source_page = list_company_source_view_page(
            store, profile_id, company_id=company_id, connection=connection, at=evaluated_at,
            limit=source_limit, offset=source_offset,
        )
        source_total_count = source_page["total_count"]
        if source_cursor is not None and (
                source_total_count == 0 or source_offset >= source_total_count):
            raise CompanyWorkspaceSourceCursorOutOfRange()
        source_views = source_page["company_sources"]
        has_more_sources = source_offset + len(source_views) < source_total_count
        next_source_cursor = (
            _encode_source_cursor(source_scope, source_offset + len(source_views))
            if has_more_sources and source_views else None
        )
        source_views = [{**row, "quality": _quality_view(row["quality"])} for row in source_views]
        company_source_ids = set(connection.execute(select(m.company_sources.c.id).where(
            m.company_sources.c.company_id == company_id)).scalars())
        source_health = _source_health(source_views)
        source_fields = (
            "id", "provider", "tenant", "career_url", "collection_strategy", "priority",
            "enabled", "origin", "confidence", "status", "last_checked", "last_success",
            "next_check", "monitoring_supported", "monitoring", "quality",
        )
        sources = [{key: row[key] for key in source_fields} for row in source_views]
        jobs = _jobs(
            connection, store, profile_id, profile_version, company_id, evaluated_at,
        )
        applications = _applications(connection, store, profile_id, profile_version, company_id)
        discovery_evidence = _discovery_evidence(
            connection, profile_id, profile_version, company_id, company["name"],
            company_source_ids,
        )
        notes = _notes(connection, store, profile_id, company_id)
        result = {
            "profile_id": profile_id, "profile_version": profile_version,
            "company": company, "domains": domains,
            "candidate_domains": candidate_domains, "sources": sources,
            "source_listing": {
                "limit": source_limit,
                "offset": source_offset,
                "total_count": source_total_count,
                "has_more": has_more_sources,
                "next_cursor": next_source_cursor,
                "truncated": source_total_count > len(source_views),
            },
            "source_health": source_health, "jobs": jobs, "applications": applications,
            "notes": notes, "discovery_evidence": discovery_evidence,
        }
    snapshot_bytes = json.dumps(
        result, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    result["source_snapshot"] = {
        "sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
        "as_of": evaluated_at.isoformat(),
        "source_ids": [row["id"] for row in sources],
        "domain_ids": [row["id"] for row in domains],
        "job_ids": [row["id"] for row in jobs],
        "application_ids": [row["id"] for row in applications],
    }
    return result
