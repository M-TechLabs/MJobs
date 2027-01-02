"""Transactional submission admission with durable live-intent evidence."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from packages.domain.safety import Decision, Policy, SubmissionContext, evaluate_submission
from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.configuration import configured_submission_policy
from services.applications.campaign_policy import (
    CampaignPolicyError,
    submission_policy_for_application,
)
from services.applications.rule_gate import evaluate_application_rules
from services.applications.source_policy_gate import evaluate_source_autosubmit
from services.applications.state_machine import is_transition_allowed
from services.applications.submission_windows import company_submission_reserves_capacity
from services.company_discovery.public_client import _parse_url
from services.dedupe.route_redirects import (
    ROUTE_CHECK_TIMEOUT_SECONDS, _domain, qualified_ats_tenant, resolve_aggregator_redirect,
)
from services.dedupe.routes import (
    canonical_destination_key, qualify_route_authority, route_underlying_key,
)
from services.tracking.applications import has_applied_tracking_evidence


GRANTED = "LIVE_SUBMISSION_INTENT_GRANTED"
CONSUMED = "LIVE_SUBMISSION_INTENT_CONSUMED"
_ROUTE_LIMIT_RECEIPT_SCHEMA = 2
_ROUTE_LIMIT_HISTORY_BOUND = 1000
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_MOCK_ATS_SUBMISSION_PATH = re.compile(
    r"^/ats/(apply|native/(?:greenhouse|lever|ashby))/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/?$"
)
_MOCK_ATS_HOSTS = frozenset({"127.0.0.1", "localhost", "mock"})
_DUPLICATE_SUBMISSION_STATES = (
    "SUBMITTING", "CONFIRMED", "SUBMISSION_UNCONFIRMED", "EXTERNALLY_APPLIED",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: object) -> bool:
    return (isinstance(value, datetime) and value.tzinfo is not None
            and value.utcoffset() is not None)


def _grant_id(receipt_id: str) -> str:
    return identity("live-submission-intent-grant", receipt_id)


def _consume_id(receipt_id: str) -> str:
    return identity("live-submission-intent-consume", receipt_id)


def _receipt_id(value: object) -> str:
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > 128):
        raise ValueError("LIVE_SUBMISSION_INTENT_INVALID")
    return value


def grant_live_submission_intent(
        store, *, receipt_id: str, profile_id: str, application_id: str,
        job_id: str, granted_at: datetime, expires_at: datetime,
        source_allowed: bool) -> dict:
    """Persist immutable user intent; no public caller is provided here."""
    receipt_id = _receipt_id(receipt_id)
    if (not all(isinstance(value, str) and value for value in (
            profile_id, application_id, job_id))
            or not _aware(granted_at) or not _aware(expires_at)
            or granted_at >= expires_at or type(source_allowed) is not bool):
        raise ValueError("LIVE_SUBMISSION_INTENT_INVALID")
    payload = {
        "receipt_id": receipt_id,
        "profile_id": profile_id,
        "application_id": application_id,
        "job_id": job_id,
        "granted_at": granted_at.isoformat(),
        "expires_at": expires_at.isoformat(),
        "source_allowed": source_allowed,
    }
    with store.engine.begin() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id).with_for_update()).mappings().one()
        if (application["profile_id"] != profile_id or application["job_id"] != job_id
                or application["target"] != "REAL"):
            raise ValueError("LIVE_SUBMISSION_INTENT_SCOPE_MISMATCH")
        connection.execute(m.audit.insert().values(
            id=_grant_id(receipt_id), entity_id=application_id,
            action=GRANTED, payload=payload, timestamp=granted_at.isoformat()))
    return payload


def _load_intent(connection, receipt_id: object, application: dict,
                 evaluated_at: datetime) -> tuple[dict | None, str | None]:
    try:
        normalized_id = _receipt_id(receipt_id)
    except ValueError:
        return None, "DURABLE_JOB_INTENT_REQUIRED"
    row = connection.execute(select(m.audit).where(
        m.audit.c.id == _grant_id(normalized_id),
        m.audit.c.action == GRANTED,
    ).with_for_update()).mappings().one_or_none()
    if row is None:
        return None, "DURABLE_JOB_INTENT_REQUIRED"
    consumed = connection.execute(select(m.audit.c.id).where(
        m.audit.c.id == _consume_id(normalized_id),
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == CONSUMED,
    )).first()
    if consumed is not None:
        return None, "JOB_INTENT_ALREADY_CONSUMED"
    payload = row["payload"]
    if not isinstance(payload, dict):
        return None, "INVALID_JOB_INTENT"
    try:
        granted_at = datetime.fromisoformat(payload["granted_at"])
        expires_at = datetime.fromisoformat(payload["expires_at"])
    except (KeyError, TypeError, ValueError):
        return None, "INVALID_JOB_INTENT"
    expected = {
        "receipt_id": normalized_id,
        "profile_id": application["profile_id"],
        "application_id": application["id"],
        "job_id": application["job_id"],
    }
    if (row["entity_id"] != application["id"]
            or any(payload.get(key) != value for key, value in expected.items())
            or type(payload.get("source_allowed")) is not bool
            or not _aware(granted_at) or not _aware(expires_at)):
        return None, "JOB_INTENT_MISMATCH"
    if not granted_at <= evaluated_at < expires_at:
        return None, "STALE_JOB_INTENT"
    return {
        **expected,
        "granted_at": granted_at,
        "expires_at": expires_at,
        "source_allowed": payload["source_allowed"],
    }, None


def _consume_intent(connection, intent: dict, application: dict,
                    consumed_at: datetime) -> bool:
    values = {
        "id": _consume_id(intent["receipt_id"]),
        "entity_id": application["id"],
        "action": CONSUMED,
        "payload": {
            "receipt_id": intent["receipt_id"],
            "profile_id": application["profile_id"],
            "application_id": application["id"],
            "job_id": application["job_id"],
            "consumed_at": consumed_at.isoformat(),
        },
        "timestamp": consumed_at.isoformat(),
    }
    if connection.dialect.name == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif connection.dialect.name == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id]).returning(m.audit.c.id)
        # psycopg may report an unknown rowcount for a successful INSERT. The
        # returned row is the atomic source of truth, including a lost race.
        return connection.execute(statement).scalar_one_or_none() == values["id"]
    else:
        raise ValueError("Unsupported database backend")
    return connection.execute(statement).rowcount == 1


def _latest_audit(connection, application_id: str, action: str) -> dict | None:
    row = connection.execute(select(m.audit).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action == action,
    ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)
        .with_for_update()).mappings().one_or_none()
    return dict(row) if row is not None else None


def _aware_timestamp(value):
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _route_digest(route):
    if not isinstance(route.get("url"), str) or len(route["url"]) > 2000:
        return None
    try:
        key = route_underlying_key(route)
    except (TypeError, ValueError):
        return None
    if not isinstance(key, str) or not key or len(key) > 2200:
        return None
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _route_limit_history(connection, application, job, *, active_attempt_id=None):
    """Return actual guarded submission route identities, or fail closed.

    Preparation choices and dry-run attempts are deliberately excluded. New
    SUBMITTING receipts bind a route digest to the immutable application scope;
    legacy receipts are bound to their immutable attempt STARTED snapshot when
    possible. An unmatched old reservation never silently frees a route slot.
    """
    from services.applications.attempt_history import (
        FINISHED, STARTED, _event_id, _steps, input_fingerprint,
    )
    if (active_attempt_id is not None
            and (not isinstance(active_attempt_id, str)
                 or not re.fullmatch(r"[0-9a-f]{32}", active_attempt_id))):
        return None, None

    routes = list(connection.execute(select(m.routes).where(
        m.routes.c.job_id == job["id"],
        m.routes.c.company_id == job["company_id"],
    ).order_by(m.routes.c.id).limit(_ROUTE_LIMIT_HISTORY_BOUND + 1)).mappings())
    if len(routes) > _ROUTE_LIMIT_HISTORY_BOUND:
        return None, None
    routes_by_id = {row["id"]: dict(row) for row in routes}
    digests = {}
    for route_id, route in routes_by_id.items():
        digest = _route_digest(route)
        if digest is not None:
            digests[route_id] = digest
    current_digest = digests.get(application["route_id"])
    if current_digest is None:
        return None, None

    # The canonical-job row is already locked by the caller. Every writer takes
    # that lock before recording SUBMITTING, so these ordinary reads observe
    # prior reservations without locking another profile/application and
    # creating an application/profile/job lock-order cycle.
    application_rows = list(connection.execute(select(
        m.applications.c.id, m.applications.c.profile_id,
        m.applications.c.job_id, m.applications.c.route_id, m.applications.c.state,
    ).where(m.applications.c.job_id == job["id"])
        .order_by(m.applications.c.id)
        .limit(_ROUTE_LIMIT_HISTORY_BOUND + 1)).mappings())
    if len(application_rows) > _ROUTE_LIMIT_HISTORY_BOUND:
        return None, None
    applications = {row["id"]: dict(row) for row in application_rows}
    if (application["id"] not in applications
            or applications[application["id"]]["profile_id"] != application["profile_id"]
            or applications[application["id"]]["route_id"] != application["route_id"]):
        return None, None
    profile_rows = connection.execute(select(m.profiles.c.id).select_from(
        m.profiles.join(m.applications,
                        m.applications.c.profile_id == m.profiles.c.id)
    ).where(m.applications.c.job_id == job["id"])).scalars()
    if {row["profile_id"] for row in applications.values()} != set(profile_rows):
        return None, None
    application_ids = set(applications)
    if not application_ids:
        return None, None

    reservations = list(connection.execute(select(m.audit).select_from(
        m.audit.join(m.applications, m.audit.c.entity_id == m.applications.c.id)
    ).where(m.applications.c.job_id == job["id"],
        m.audit.c.action == "SUBMITTING",
    ).order_by(m.audit.c.timestamp, m.audit.c.id)
        .limit(_ROUTE_LIMIT_HISTORY_BOUND + 1)).mappings())
    if len(reservations) > _ROUTE_LIMIT_HISTORY_BOUND:
        return None, None

    attempt_rows = list(connection.execute(select(
        m.attempts.c.id, m.attempts.c.application_id,
        m.attempts.c.state, m.attempts.c.started_at, m.attempts.c.steps,
    ).select_from(m.attempts.join(
        m.applications, m.attempts.c.application_id == m.applications.c.id
    )).where(m.applications.c.job_id == job["id"])
        .order_by(m.attempts.c.started_at, m.attempts.c.id)
        .limit(_ROUTE_LIMIT_HISTORY_BOUND + 1)).mappings())
    if len(attempt_rows) > _ROUTE_LIMIT_HISTORY_BOUND:
        return None, None
    event_ids = [_event_id(action, row["id"])
                 for row in attempt_rows for action in (STARTED, FINISHED)]
    events = {}
    for offset in range(0, len(event_ids), 500):
        batch = event_ids[offset:offset + 500]
        events.update({row["id"]: dict(row) for row in connection.execute(
            select(m.audit).where(m.audit.c.id.in_(batch)).limit(
                _ROUTE_LIMIT_HISTORY_BOUND + 1)).mappings()})
    if len(events) > _ROUTE_LIMIT_HISTORY_BOUND * 2:
        return None, None

    attempts_by_application = {identifier: [] for identifier in applications}
    attempts_by_id = {}
    proven_unsent_attempts = set()
    active_attempt_seen = active_attempt_id is None
    active_attempt_started_at = None
    for attempt in attempt_rows:
        owner = applications.get(attempt["application_id"])
        if owner is None:
            return None, None
        event = events.get(_event_id(STARTED, attempt["id"]))
        if event is None:
            if attempt["state"] == "DRY_RUN_COMPLETE":
                # Older finalized dry runs may predate immutable STARTED
                # snapshots. Their terminal state proves no submit click ran.
                continue
            return None, None
        payload = event.get("payload")
        snapshot = payload.get("snapshot") if isinstance(payload, dict) else None
        snapshot_route_id = snapshot.get("route_id") if isinstance(snapshot, dict) else None
        if (event.get("entity_id") != owner["id"] or event.get("action") != STARTED
                or not isinstance(payload, dict) or payload.get("schema_version") != 1
                or payload.get("attempt_id") != attempt["id"]
                or not isinstance(snapshot, dict)
                or payload.get("input_fingerprint") != input_fingerprint(snapshot)
                or snapshot.get("profile_id") != owner["profile_id"]
                or not isinstance(snapshot_route_id, str)
                or snapshot_route_id not in routes_by_id
                or not isinstance(snapshot.get("mode"), str)
                or snapshot.get("mode") not in {"DRY_RUN", "MOCK_SUBMISSION"}):
            return None, None
        if attempt["id"] == active_attempt_id and (
                type(payload.get("schema_version")) is not int
                or set(payload) != {"schema_version", "attempt_id", "adapter",
                                    "input_fingerprint", "browser_session", "snapshot"}
                or payload.get("adapter") != "mock-ats"
                or payload.get("browser_session") != identity(
                    "mock-browser-profile", owner["id"])
                or set(snapshot) != {"route_id", "provider", "tenant", "requisition",
                                     "route_url_sha256", "profile_id", "profile_version",
                                     "document_version", "documents", "supporting_documents",
                                     "mode"}):
            return None, None
        route = routes_by_id[snapshot_route_id]
        if (snapshot.get("provider") != route["provider"]
                or snapshot.get("tenant") != route["tenant"]
                or snapshot.get("requisition") != route["requisition"]
                or snapshot_route_id not in digests
                or not isinstance(route.get("url"), str)
                or snapshot.get("route_url_sha256") != hashlib.sha256(
                    route["url"].encode("utf-8")).hexdigest()):
            return None, None
        started_at = _aware_timestamp(event.get("timestamp"))
        if started_at is None:
            return None, None
        row_started_at = _aware_timestamp(attempt.get("started_at"))
        if snapshot["mode"] == "MOCK_SUBMISSION":
            route_digest = digests[snapshot_route_id]
            raw_steps = attempt.get("steps")
            parsed_steps = _steps(raw_steps)
            if (not isinstance(raw_steps, list) or len(raw_steps) > 100
                    or parsed_steps != raw_steps):
                return None, None
            if attempt["id"] == active_attempt_id:
                active_attempt_seen = True
                active_attempt_started_at = started_at
                # Only the exact caller-owned, pre-admission attempt may be
                # omitted from history. It must still be on the current exact
                # application/profile/revision/route and stop at validation.
                if (application["target"] != "MOCK"
                        or owner["id"] != application["id"]
                        or attempt["state"] != "RUNNING"
                        or row_started_at != started_at
                        or application["state"] != "READY_TO_SUBMIT"
                        or snapshot.get("profile_id") != application["profile_id"]
                        or snapshot.get("profile_version") != application["profile_version"]
                        or snapshot.get("document_version") != application["document_version"]
                        or snapshot_route_id != application["route_id"]
                        or parsed_steps.count("VALIDATE:COMPLETED") != 1
                        or not parsed_steps or parsed_steps[-1] != "VALIDATE:COMPLETED"
                        or any(step.split(":", 1)[0] in {
                            "SUBMIT", "VERIFY_CONFIRMATION"} for step in parsed_steps)):
                    return None, None
                continue
            attempts_by_application[owner["id"]].append(
                (attempt["id"], started_at, route_digest))
            attempts_by_id[attempt["id"]] = {
                "owner_id": owner["id"], "started_at": started_at,
                "row_started_at": row_started_at, "route_id": snapshot_route_id,
                "route_digest": route_digest,
            }
            if attempt["state"] != "RUNNING":
                finished = events.get(_event_id(FINISHED, attempt["id"]))
                finished_payload = finished.get("payload") if finished else None
                safe_terminal_states = {
                    "FAILED", "REVIEW_REQUIRED", "AUTH_REQUIRED",
                    "USER_INTERVENTION_REQUIRED",
                }
                if (finished is not None
                        and finished.get("entity_id") == owner["id"]
                        and finished.get("action") == FINISHED
                        and isinstance(finished_payload, dict)
                        and set(finished_payload) == {
                            "schema_version", "attempt_id", "state", "finished_at",
                            "current_step", "error_code", "confirmation"}
                        and finished_payload.get("schema_version") == 1
                        and finished_payload.get("attempt_id") == attempt["id"]
                        and finished_payload.get("state") == attempt["state"]
                        and attempt["state"] in safe_terminal_states
                        and row_started_at == started_at
                        and (finished_payload.get("error_code") is None
                             or (isinstance(finished_payload.get("error_code"), str)
                                 and 0 < len(finished_payload["error_code"]) <= 80))
                        and finished_payload.get("confirmation") is None
                        and finished_payload.get("current_step") == (
                            parsed_steps[-1].split(":", 1)[0] if parsed_steps else None)
                        and _aware_timestamp(finished.get("timestamp")) is not None
                        and _aware_timestamp(finished_payload.get("finished_at"))
                        == _aware_timestamp(finished.get("timestamp"))
                        and _aware_timestamp(finished.get("timestamp")) >= started_at
                        and not any(step.split(":", 1)[0] in {
                            "SUBMIT", "VERIFY_CONFIRMATION"} for step in parsed_steps)):
                    proven_unsent_attempts.add(attempt["id"])

    if not active_attempt_seen:
        return None, None

    reserved = set()
    timeline_by_application = {identifier: [] for identifier in applications}
    declared_bound_attempt_ids = {
        row["payload"].get("attempt_id") for row in reservations
        if isinstance(row.get("payload"), dict)
        and row["payload"].get("schema_version") == 2
        and isinstance(row["payload"].get("attempt_id"), str)
    }
    seen_bound_attempt_ids = set()
    for row in reservations:
        owner = applications.get(row.get("entity_id"))
        if owner is None:
            return None, None
        payload = row.get("payload")
        if not isinstance(payload, dict):
            return None, None
        timestamp = _aware_timestamp(row.get("timestamp"))
        if timestamp is None:
            return None, None
        if (active_attempt_id is not None
                and owner["id"] == application["id"]
                and timestamp >= active_attempt_started_at):
            # Only a receipt from another application can postdate this exact
            # pre-admission attempt without an exact binding to it.
            return None, None
        if "route_key_sha256" in payload:
            route_id = payload.get("route_id")
            digest = payload.get("route_key_sha256")
            schema_version = payload.get("schema_version")
            expected_fields = {"provider", "schema_version", "profile_id", "job_id",
                               "route_id", "route_key_sha256"}
            if schema_version == 2:
                expected_fields.add("attempt_id")
            if (set(payload) != expected_fields
                    or payload.get("provider") not in ("mock-ats", "live-admission")
                    or type(schema_version) is not int
                    or schema_version not in (1, 2)
                    or payload.get("profile_id") != owner["profile_id"]
                    or payload.get("job_id") != job["id"]
                    or not isinstance(route_id, str) or route_id not in digests
                    or not isinstance(digest, str) or not _SHA256_HEX.fullmatch(digest)
                    or digest != digests[route_id]):
                return None, None
            bound_attempt_id = payload.get("attempt_id") if schema_version == 2 else None
            if schema_version == 2:
                if (not isinstance(bound_attempt_id, str)
                        or not re.fullmatch(r"[0-9a-f]{32}", bound_attempt_id)):
                    return None, None
                bound = attempts_by_id.get(bound_attempt_id)
                if (payload.get("provider") != "mock-ats"
                        or bound is None
                        or bound["owner_id"] != owner["id"]
                        or bound["route_id"] != route_id
                        or bound["route_digest"] != digest
                        or bound["row_started_at"] != bound["started_at"]
                        or bound["started_at"] > timestamp):
                    return None, None
                if bound_attempt_id in seen_bound_attempt_ids:
                    return None, None
                seen_bound_attempt_ids.add(bound_attempt_id)
            reserved.add(digest)
            timeline_by_application[owner["id"]].append(
                (timestamp, row["id"], False, digest, bound_attempt_id))
        elif set(payload) == {"provider"} and payload.get("provider") in (
                "mock-ats", "live-admission"):
            timeline_by_application[owner["id"]].append(
                (timestamp, row["id"], True, None, None))
        else:
            return None, None

    for owner_id, timeline in timeline_by_application.items():
        timeline.sort(key=lambda item: (item[0], item[1]))
        if any(timeline[index][0] == timeline[index + 1][0]
               for index in range(len(timeline) - 1)):
            return None, None
        attempts = attempts_by_application[owner_id]
        used_attempts = set()
        for index, (timestamp, _event_id_value, is_legacy, receipt_digest,
                    bound_attempt_id) in enumerate(timeline):
            next_timestamp = timeline[index + 1][0] if index + 1 < len(timeline) else None
            if bound_attempt_id is not None:
                candidates = [position for position, (attempt_id, started_at, _digest)
                              in enumerate(attempts)
                              if position not in used_attempts
                              and attempt_id == bound_attempt_id
                              and started_at <= timestamp]
                if len(candidates) != 1:
                    return None, None
            else:
                candidates = [
                    position for position, (_attempt_id, started_at, _digest)
                    in enumerate(attempts)
                    if (position not in used_attempts
                        and attempts[position][0] not in declared_bound_attempt_ids
                        and started_at >= timestamp)
                    and (next_timestamp is None or started_at < next_timestamp)
                ]
            if len(candidates) > 1:
                return None, None
            if len(candidates) == 1:
                position = candidates[0]
                if (not is_legacy and attempts[position][2] != receipt_digest):
                    return None, None
                used_attempts.add(position)
                if is_legacy:
                    reserved.add(attempts[position][2])
                continue
            if not is_legacy:
                continue
            # A legacy reservation with no attempt is inferable only for one
            # latest still-active application claim whose route is persisted.
            if (index == len(timeline) - 1
                    and applications[owner_id]["state"] in {
                        "SUBMITTING", "SUBMISSION_UNCONFIRMED"}
                    and applications[owner_id]["route_id"] in digests):
                reserved.add(digests[applications[owner_id]["route_id"]])
                continue
            return None, None

        # Every submission-mode attempt must be fenced by a persisted receipt.
        # An orphan attempt is ambiguous, not a free slot.
        unmatched_attempt_ids = {
            attempt_id for position, (attempt_id, _started_at, _digest) in enumerate(attempts)
            if position not in used_attempts
        }
        if not unmatched_attempt_ids.issubset(proven_unsent_attempts):
            return None, None
    return reserved, current_digest


def _validated_materials(connection, application: dict) -> tuple[bool, bool, bool]:
    documents = [dict(row) for row in connection.execute(select(m.documents).where(
        m.documents.c.application_id == application["id"],
        m.documents.c.version == application["document_version"],
        m.documents.c.profile_version == application["profile_version"],
    ).with_for_update()).mappings()]
    validation = _latest_audit(
        connection, application["id"], "DOCUMENTS_VALIDATED")
    payload = validation["payload"] if validation is not None else None
    evidence = payload.get("documents") if isinstance(payload, dict) else None
    by_id = ({row.get("id"): row for row in evidence}
             if isinstance(evidence, list)
             and all(isinstance(row, dict) for row in evidence) else {})
    quality_approved = bool(
        documents
        and isinstance(payload, dict)
        and payload.get("profile_version") == application["profile_version"]
        and isinstance(evidence, list)
        and len(by_id) == len(evidence) == len(documents)
        and all(
            document["id"] in by_id
            and by_id[document["id"]].get("fact_ids") == document["fact_ids"]
            and by_id[document["id"]].get("sha256") == document["sha256"]
            and by_id[document["id"]].get("claim_validation")
            == (document.get("generation_context") or {}).get("claim_validation")
            for document in documents
        )
    )

    selected = application.get("fact_ids")
    fact_rows = []
    if (isinstance(selected, list) and selected
            and all(isinstance(fact_id, str) and fact_id for fact_id in selected)
            and len(set(selected)) == len(selected)):
        fact_rows = [dict(row) for row in connection.execute(select(m.facts).where(
            m.facts.c.profile_id == application["profile_id"],
            m.facts.c.version == application["profile_version"],
            m.facts.c.fact_id.in_(selected),
        )).mappings()]
    facts_verified = bool(
        quality_approved
        and len(fact_rows) == len(selected or ())
        and {row["fact_id"] for row in fact_rows} == set(selected or ())
        and all(
            row["verified"] is True
            and row["user_approved"] is True
            and isinstance(row["source"], str) and bool(row["source"].strip())
            and isinstance(row["text"], str) and bool(row["text"].strip())
            and type(row["confidence"]) in (int, float)
            and row["confidence"] >= 80
            for row in fact_rows
        )
    )

    preflight = _latest_audit(
        connection, application["id"], "APPLICATION_QUESTION_PREFLIGHT")
    preflight_payload = preflight["payload"] if preflight is not None else None
    answer_review = (preflight_payload.get("answer_review", [])
                     if isinstance(preflight_payload, dict) else None)
    sensitive_answers_approved = bool(
        isinstance(preflight_payload, dict)
        and preflight_payload.get("result") == "PASS"
        and preflight_payload.get("profile_version") == application["profile_version"]
        and preflight_payload.get("document_version") == application["document_version"]
        and preflight_payload.get("route_id") == application["route_id"]
        and preflight_payload.get("missing") == []
        and isinstance(answer_review, list)
        and all(isinstance(row, dict) and row.get("review_required") is False
                for row in answer_review)
    )
    return quality_approved, facts_verified, sensitive_answers_approved


def _submission_destination_key(route: dict) -> str | None:
    """Derive canonical destination identity for duplicate-submission checks only.

    Extends canonical_destination_key without loosening public route projection
    or adapter normalization contracts:
    - Verified Ashby routes whose stored opaque requisition differs from the
      URL requisition still identify the same Ashby posting by (company, ashby,
      tenant, URL requisition).
    - Verified mock-ATS routes pointing to the same loopback origin, surface
      (apply or native/<provider>), and URL requisition identify the same local
      submission destination even when stored requisitions are opaque.
    """
    if route.get("authority") == "VERIFIED_ATS":
        company_id = route.get("company_id")
        provider = route.get("provider")
        tenant = route.get("tenant")
        url = route.get("url")
        if (isinstance(company_id, str) and company_id.strip() and len(company_id) <= 128
                and isinstance(provider, str) and provider
                and isinstance(tenant, str) and tenant.strip() and len(tenant) <= 128
                and isinstance(url, str) and url and len(url) <= 2048):
            provider_key = provider.casefold()
            company_key = company_id.strip().casefold()
            tenant_key = tenant.strip().casefold()
            if provider_key == "ashby":
                from services.applications.adapters.ashby import (
                    AshbyApplicationAdapter,
                )
                normalized = AshbyApplicationAdapter().normalize_route(
                    {"provider": "ashby", "url": url, "tenant": tenant},
                )
                if isinstance(normalized, dict):
                    norm_provider = normalized.get("provider")
                    norm_tenant = normalized.get("tenant")
                    norm_req = normalized.get("requisition")
                    if (isinstance(norm_provider, str) and norm_provider.casefold() == "ashby"
                            and isinstance(norm_tenant, str) and norm_tenant.casefold() == tenant_key
                            and isinstance(norm_req, str) and norm_req.strip() and len(norm_req) <= 128):
                        return f"ats:{company_key}:ashby:{norm_tenant.casefold()}:{norm_req.casefold()}"
            elif (provider_key == "mock-ats"
                  and url == url.strip() and "\\" not in url
                  and not any(ord(ch) < 32 for ch in url)):
                try:
                    parsed = urlsplit(url)
                    port = parsed.port
                except ValueError:
                    parsed = None
                    port = None
                if (parsed is not None
                        and parsed.scheme.isascii() and parsed.scheme.casefold() == "http"
                        and parsed.netloc.isascii() and parsed.path.isascii()
                        and parsed.username is None and parsed.password is None
                        and not parsed.fragment and parsed.hostname):
                    host = parsed.hostname.casefold()
                    match = _MOCK_ATS_SUBMISSION_PATH.fullmatch(parsed.path)
                    if host in _MOCK_ATS_HOSTS and match is not None:
                        netloc = host if port in (None, 80) else f"{host}:{port}"
                        surface = match.group(1).casefold()
                        url_req = match.group(2).casefold()
                        return f"mock-ats:{company_key}:{tenant_key}:{netloc}:{surface}:{url_req}"
    return canonical_destination_key(route)


def _duplicate_submission_exists(connection, application: dict, job: dict) -> bool:
    """Refuse a second submission when durable evidence proves a prior one.

    The canonical job/profile unique key stops a second application row for the
    same job, but duplicate canonical jobs can still carry distinct route rows
    for the same employer requisition or canonical URL. Compare the existing
    route identity without relying on provider/tenant labels so those aliases
    cannot receive two submissions for one profile. Restored applications keep
    durable tracking evidence in audit history and external-report targets, so
    both the current row and its route aliases remain closed after a restore.
    """
    current = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"],
        m.routes.c.job_id == job["id"],
        m.routes.c.company_id == job["company_id"],
    )).mappings().one_or_none()
    if current is None:
        return False
    current_row = dict(current)
    try:
        current_key = route_underlying_key(current_row)
    except (TypeError, ValueError):
        return False
    rows = connection.execute(select(
        m.applications.c.id.label("application_id"),
        m.applications.c.state.label("application_state"),
        m.applications.c.target.label("application_target"),
        m.applications.c.submitted_at.label("application_submitted_at"),
        m.routes.c.id.label("route_id"), m.routes.c.job_id,
        m.routes.c.company_id, m.routes.c.provider, m.routes.c.tenant,
        m.routes.c.requisition, m.routes.c.url,
    ).select_from(m.applications.join(
        m.routes, m.applications.c.route_id == m.routes.c.id,
    )).where(
        m.applications.c.profile_id == application["profile_id"],
    ).order_by(m.routes.c.id).limit(_ROUTE_LIMIT_HISTORY_BOUND + 1)).mappings().all()
    if len(rows) > _ROUTE_LIMIT_HISTORY_BOUND:
        return True
    candidate_routes = [
        {
            "id": row["route_id"], "job_id": row["job_id"],
            "company_id": row["company_id"], "provider": row["provider"],
            "tenant": row["tenant"], "requisition": row["requisition"],
            "url": row["url"],
        }
        for row in rows
    ]
    qualified_routes = qualify_route_authority(connection, [current_row, *candidate_routes])
    qualified_current = qualified_routes[0]
    qualified_candidates = qualified_routes[1:]
    try:
        current_canonical = _submission_destination_key(qualified_current)
    except (TypeError, ValueError):
        current_canonical = None
    for row, route, qualified_route in zip(rows, candidate_routes, qualified_candidates):
        try:
            matches_route = route_underlying_key(route) == current_key
            if not matches_route and current_canonical is not None:
                matches_route = _submission_destination_key(qualified_route) == current_canonical
        except (TypeError, ValueError):
            return True
        if not matches_route:
            continue
        if row["application_id"] != application["id"]:
            if (row["application_state"] in _DUPLICATE_SUBMISSION_STATES
                    or row["application_target"] == "EXTERNAL_REPORTED"
                    or row["application_submitted_at"] is not None):
                return True
        elif (row["application_target"] == "EXTERNAL_REPORTED"
              or row["application_state"] == "SUBMISSION_UNCONFIRMED"):
            return True
        if has_applied_tracking_evidence(
                connection, application["profile_id"], row["application_id"]):
            return True
    return False


def _context(application: dict, match: dict, confidence: float, hourly: int,
             daily: int, company: int, evaluated_at: datetime,
             intent: dict | None, barrier: str | None,
             materials: tuple[bool, bool, bool], duplicate: bool = False) -> SubmissionContext:
    is_live = application["target"] == "REAL"
    quality_approved, facts_verified, sensitive_answers_approved = materials
    return SubmissionContext(
        target="EXTERNAL" if is_live else "MOCK",
        state=application["state"],
        user_enabled=bool(intent) if is_live else False,
        actual_user_intended_job=bool(intent) if is_live else False,
        job_id=application["job_id"] if is_live else "",
        intent_receipt_id=intent["receipt_id"] if intent else "",
        intent_job_id=intent["job_id"] if intent else "",
        intent_granted_at=intent["granted_at"] if intent else None,
        intent_expires_at=intent["expires_at"] if intent else None,
        evaluated_at=evaluated_at if intent else None,
        match_score=match["score"], confidence=confidence,
        quality_approved=quality_approved, facts_verified=facts_verified,
        source_allowed=(intent["source_allowed"] if intent else not is_live),
        sensitive_answers_approved=sensitive_answers_approved,
        duplicate=duplicate,
        hourly_count=hourly, daily_count=daily, company_count=company,
        barrier=barrier,
    )



ROUTE_CHECKED = "APPLICATION_SUBMISSION_ROUTE_CHECKED"
_ROUTE_CHECK_REASONS = frozenset({
    "CLIENT_CLOSED", "CONTENT_ENCODING_UNSUPPORTED", "DNS_BUSY", "DNS_EMPTY",
    "DNS_INVALID", "DNS_NOT_GLOBAL", "DNS_PRIVATE", "FETCH_DEADLINE",
    "NETWORK_FAILED", "HTTP_STATUS_BLOCKED", "HTTP_STATUS_ERROR",
    "REDIRECT_BLOCKED", "REDIRECT_LIMIT",
    "REDIRECT_LOCATION_MISSING", "REQUEST_BUDGET", "RESPONSE_HEADERS_TOO_LARGE",
    "RESPONSE_TOO_LARGE", "ROBOTS_DENIED", "ROBOTS_UNAVAILABLE", "URL_NOT_ALLOWED",
})


@dataclass(frozen=True)
class _RouteCheck:
    """Private one-call snapshot; never accepted from an API or saved as authority."""
    input_sha256: str
    route: dict
    domains: tuple[str, ...]
    tenants: tuple[dict, ...]
    result: dict | None = None
    completed_monotonic: float | None = None


def _route_check_snapshot(connection, application, job, profile, intent):
    route = connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"],
        m.routes.c.job_id == application["job_id"],
        m.routes.c.company_id == job["company_id"],
    ).with_for_update()).mappings().one_or_none()
    if route is None:
        return Decision(False, ("APPLICATION_ROUTE_CHANGED",))
    route = dict(route)
    # Bound identity input cardinality. Do not silently ignore excess evidence.
    domains = [dict(row) for row in connection.execute(select(m.company_domains).where(
        m.company_domains.c.company_id == route["company_id"],
        m.company_domains.c.verified.is_(True),
    ).order_by(m.company_domains.c.id).limit(101).with_for_update()).mappings()]
    tenants = [dict(row) for row in connection.execute(select(m.company_ats_tenants).where(
        m.company_ats_tenants.c.company_id == route["company_id"],
    ).order_by(m.company_ats_tenants.c.id).limit(101).with_for_update()).mappings()]
    if len(domains) > 100 or len(tenants) > 100:
        return Decision(False, ("APPLICATION_ROUTE_EVIDENCE_UNAVAILABLE",))
    parsed = _parse_url(route["url"])
    if parsed is None:
        return Decision(False, ("APPLICATION_ROUTE_DISCOVERY_BLOCKED",))
    normalized_domains = tuple(domain for domain in (
        _domain(row["domain"]) for row in domains) if domain)
    # Board/provider labels rank provenance; only the actual public URL and
    # current company evidence can exempt a destination from the fresh probe.
    if (any(parsed[1] == domain or parsed[1].endswith("." + domain)
            for domain in normalized_domains)
            or qualified_ats_tenant(route["url"], tenants) is not None):
        return None
    authority = qualify_route_authority(connection, [route])[0]["authority"]
    documents = [dict(row) for row in connection.execute(select(
        m.documents.c.id, m.documents.c.kind, m.documents.c.profile_version,
        m.documents.c.version, m.documents.c.fact_ids, m.documents.c.sha256,
        m.documents.c.template, m.documents.c.generation_model,
    ).where(
        m.documents.c.application_id == application["id"],
        m.documents.c.version == application["document_version"],
    ).order_by(m.documents.c.id).with_for_update()).mappings()]
    binding = {
        "application": {key: application[key] for key in (
            "id", "job_id", "route_id", "profile_id", "target", "profile_version",
            "document_version", "fact_ids")},
        "current_profile_version": profile["version"],
        "route": route, "route_authority": authority,
        "domains": domains, "tenants": tenants,
        "documents": documents,
        "intent": {**intent, "granted_at": intent["granted_at"].isoformat(),
                   "expires_at": intent["expires_at"].isoformat()},
    }
    digest = hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=True).encode()).hexdigest()
    return _RouteCheck(digest, route, normalized_domains, tuple(tenants))


def _route_check_result(result, snapshot):
    """Keep a verified destination private; audit only fixed codes and hashes."""
    if not isinstance(result, dict):
        return {"status": "INVALID", "reason": "INVALID_RESULT"}
    status = result.get("status")
    if not isinstance(status, str):
        return {"status": "INVALID", "reason": "INVALID_RESULT"}
    if status == "UNRESOLVED":
        return {"status": "UNRESOLVED"}
    if status == "BLOCKED":
        reason = result.get("reason")
        return {"status": "BLOCKED", "reason": (
            reason if isinstance(reason, str) and reason in _ROUTE_CHECK_REASONS
            else "PROBE_UNAVAILABLE")}
    if status not in {"RESOLVED_EMPLOYER_ROUTE", "RESOLVED_ATS_ROUTE"}:
        return {"status": "INVALID", "reason": "INVALID_RESULT"}
    candidate = result.get("candidate_url")
    if not isinstance(candidate, str) or not candidate or len(candidate) > 2000:
        return {"status": "INVALID", "reason": "INVALID_RESULT"}
    try:
        parsed = urlsplit(candidate)
        if (_parse_url(candidate) is None or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or parsed.port not in (None, 443)):
            raise ValueError()
        if status == "RESOLVED_ATS_ROUTE":
            tenant = qualified_ats_tenant(candidate, snapshot.tenants)
            valid = bool(tenant and tenant == {
                "provider": result.get("provider"), "tenant": result.get("tenant")})
        else:
            host = parsed.hostname.casefold().rstrip(".")
            valid = any(host == domain.casefold().rstrip(".")
                        or host.endswith("." + domain.casefold().rstrip("."))
                        for domain in snapshot.domains)
        if not valid:
            raise ValueError()
    except (ValueError, TypeError):
        return {"status": "INVALID", "reason": "DESTINATION_NOT_VERIFIED"}
    return {"status": status, "candidate_url_sha256": hashlib.sha256(candidate.encode()).hexdigest()}


def _record_route_check(store, connection, application_id, probe, *, status=None, reason=None):
    payload = {
        "schema_version": 1, "source_route_id": probe.route["id"],
        "input_sha256": probe.input_sha256,
        **(probe.result or {"status": "INVALID", "reason": "INVALID_RESULT"}),
    }
    if status is not None:
        payload["status"] = status
    if reason is not None:
        payload["reason"] = reason
    store._audit(connection, application_id, ROUTE_CHECKED, payload)


def authorize_submission(
        store, application_id: str, confidence: float, policy: Policy | None = None,
        *, intent_receipt_id: str | None = None, barrier: str | None = None,
        check=None, active_attempt_id: str | None = None,
        field_confidences: dict[str, float] | None = None) -> Decision:
    """Check a REAL route outside locks, then atomically revalidate and claim.

    Disabled or otherwise inadmissible requests never fetch. The deployment's
    external gate remains OFF. A redirect candidate never changes the selected
    route. Failed probes require review; a completed unresolved attempt may
    continue only when every existing submission gate still permits it.
    """
    first = _authorize_transaction(store, application_id, confidence, policy,
        intent_receipt_id=intent_receipt_id, barrier=barrier, check=check,
        active_attempt_id=active_attempt_id,
        field_confidences=field_confidences)
    if isinstance(first, Decision):
        return first
    if check:
        check()
    result = resolve_aggregator_redirect(first.route["url"], verified_domains=first.domains,
                                         ats_tenants=first.tenants, check=check)
    # Cancellation is never converted into an unresolved or failed-but-admitted probe.
    if check:
        check()
    probe = replace(first, result=_route_check_result(result, first),
                    completed_monotonic=time.monotonic())
    return _authorize_transaction(store, application_id, confidence, policy,
        intent_receipt_id=intent_receipt_id, barrier=barrier, check=check,
        active_attempt_id=active_attempt_id, probe=probe,
        field_confidences=field_confidences)


def _authorize_transaction(
        store, application_id, confidence, policy, *, intent_receipt_id,
        barrier, check, active_attempt_id=None, probe=None,
        field_confidences=None):
    if policy is None:
        policy = configured_submission_policy()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        owner = connection.execute(select(m.applications.c.profile_id).where(
            m.applications.c.id == application_id,
        )).scalar_one()
        profile = connection.execute(select(m.profiles).where(
            m.profiles.c.id == owner).with_for_update()).mappings().one()
        application = dict(connection.execute(select(m.applications).where(
            m.applications.c.id == application_id).with_for_update()).mappings().one())
        if application["profile_id"] != profile["id"]:
            raise ValueError("APPLICATION_PROFILE_CHANGED")
        try:
            policy = submission_policy_for_application(connection, application, policy)
        except CampaignPolicyError as error:
            return Decision(False, (str(error),))
        if application["target"] not in ("MOCK", "REAL"):
            return Decision(False, ("INVALID_SUBMISSION_TARGET",))
        if active_attempt_id is not None and application["target"] != "MOCK":
            return Decision(False, ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        materials = ((True, True, True) if application["target"] == "MOCK"
                     else _validated_materials(connection, application))
        if (active_attempt_id is not None
                and profile["version"] != application["profile_version"]):
            return Decision(False, ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        if check:
            check()
        job = dict(connection.execute(select(m.jobs).where(
            m.jobs.c.id == application["job_id"]).with_for_update()).mappings().one())
        timestamp = _utc_now()
        from services.discovery.lifecycle import CLOSED_STATES
        if job["attributes"].get("status") in CLOSED_STATES:
            return Decision(False, ("JOB_CLOSED",))
        match = dict(connection.execute(select(m.matches).where(
            m.matches.c.job_id == job["id"],
            m.matches.c.profile_id == application["profile_id"],
            m.matches.c.profile_version == application["profile_version"],
        )).mappings().one())
        if match.get("score") is None:
            return Decision(False, ("MATCH_SCORE_UNAVAILABLE",))
        submitted = select(func.count()).select_from(
            m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id)
        ).where(
            m.applications.c.profile_id == application["profile_id"],
            m.applications.c.state.in_([
                "SUBMITTING", "CONFIRMED", "SUBMISSION_UNCONFIRMED"]),
        )
        hourly = connection.execute(submitted.where(
            m.applications.c.submitted_at >= (
                timestamp - timedelta(hours=1)).isoformat())).scalar_one()
        daily = connection.execute(submitted.where(
            m.applications.c.submitted_at >= (
                timestamp - timedelta(days=1)).isoformat())).scalar_one()
        company = 0
        if policy.company_limit:
            # Stored timestamps are strings and can include offsets or unknown
            # restore values. Only proven old confirmations release this cap;
            # unresolved outcomes retain their conservative reservation.
            company_rows = submitted.with_only_columns(
                m.applications.c.state, m.applications.c.submitted_at,
            ).where(m.jobs.c.company_id == job["company_id"]).execution_options(
                yield_per=100)
            with connection.execute(company_rows) as rows:
                for state, submitted_at in rows:
                    if check:
                        check()
                    if company_submission_reserves_capacity(
                            state, submitted_at, evaluated_at=timestamp):
                        company += 1
                        # The policy needs only whether the cap is reached; do
                        # not fetch more history or private application fields.
                        if company >= policy.company_limit:
                            break
        intent = None
        intent_error = None
        if application["target"] == "REAL":
            intent, intent_error = _load_intent(
                connection, intent_receipt_id, application, timestamp)
        duplicate = _duplicate_submission_exists(connection, application, job)
        decision = evaluate_submission(_context(
            application, match, confidence, hourly, daily, company,
            timestamp, intent, barrier, materials, duplicate), policy)
        if intent_error and intent_error not in decision.reasons:
            decision = Decision(False, (*decision.reasons, intent_error))
        if not decision.allowed:
            return decision
        # MJ-REQ-140 / MJ-REQ-150: numeric per-field classification confidence gate.
        if field_confidences is not None:
            from urllib.parse import urlsplit
            from services.applications.form_classification_receipts import (
                _MOCK_STAGE_IDENTITIES,
                has_acceptable_field_classification_confidence,
            )
            from services.applications.owned_ats_execution import native_route
            from services.applications.owned_ats_fixture import OwnedATSFixtureError

            expected_identities = None
            if application["target"] == "MOCK":
                route_row = connection.execute(select(m.routes).where(
                    m.routes.c.id == application["route_id"],
                    m.routes.c.job_id == job["id"],
                    m.routes.c.company_id == job["company_id"],
                )).mappings().one_or_none()
                if route_row is not None and route_row.get("provider") == "mock-ats":
                    try:
                        parts = urlsplit(route_row.get("url", ""))
                        route_origin = (f"{parts.scheme}://{parts.netloc}"
                                        if parts.scheme and parts.netloc else "")
                        native_for_conf = (
                            native_route(route_row, route_origin) if route_origin else None
                        )
                    except (TypeError, ValueError, OwnedATSFixtureError):
                        native_for_conf = object()
                    if native_for_conf is None:
                        expected_identities = _MOCK_STAGE_IDENTITIES
            if not has_acceptable_field_classification_confidence(
                field_confidences,
                expected_identities=expected_identities,
                minimum_confidence=policy.minimum_confidence,
            ):
                return Decision(False, ("FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD",))
        # MJ-REQ-125 source submission policy: the per-source autosubmit row,
        # the profile's global Auto Submit switch and the deployment gate must
        # all authorize this route provider. Invalid stored policy fails closed.
        if application["target"] == "REAL":
            route_provider = connection.execute(select(m.routes.c.provider).where(
                m.routes.c.id == application["route_id"],
                m.routes.c.job_id == application["job_id"],
                m.routes.c.company_id == job["company_id"],
            )).scalar_one_or_none()
            try:
                source_profile = store.profile(
                    application["profile_id"], connection=connection,
                )
            except Exception:
                source_profile = None
            source_decision = evaluate_source_autosubmit(
                source_profile, route_provider,
                external_submissions_enabled=policy.external_submissions_enabled,
            )
            if not source_decision.allowed:
                return source_decision
        # MJ-REQ-150: an application whose saved automation mode is AUTO_SUBMIT
        # may proceed only when every auto-submit rule criterion passes. This
        # gate can only refuse; other modes keep the existing gates alone and
        # external submission remains OFF by default.
        saved_mode = connection.execute(
            select(m.application_automation_mode_changes.c.mode).where(
                m.application_automation_mode_changes.c.profile_id
                == application["profile_id"],
                m.application_automation_mode_changes.c.application_id
                == application["id"],
            ).order_by(m.application_automation_mode_changes.c.revision.desc())
            .limit(1)
        ).scalar_one_or_none()
        if saved_mode == "AUTO_SUBMIT":
            from services.applications import auto_submit_facts
            auto_submit_decision = (
                auto_submit_facts.evaluate_auto_submit_rule_for_application(
                    connection, application,
                    external_submissions_enabled=policy.external_submissions_enabled,
                )
            )
            if not auto_submit_decision.allowed:
                return Decision(False, auto_submit_decision.reasons)
        # Optional MJ-REQ-149 rules: disabled by default (returns None); when enabled
        # they can only refuse and never replace the gates above or below.
        rule_decision = evaluate_application_rules(connection, application, job, match)
        if rule_decision is not None and not rule_decision.allowed:
            return rule_decision
        route_reservations, route_digest = _route_limit_history(
            connection, application, job, active_attempt_id=active_attempt_id)
        if route_reservations is None or route_digest is None:
            return Decision(False, ("APPLICATION_ROUTE_LIMIT_HISTORY_UNAVAILABLE",))
        route_limit = policy.max_application_routes_per_canonical_job
        if (route_limit == 0
                or (route_digest not in route_reservations
                    and len(route_reservations) >= route_limit)):
            return Decision(False, ("APPLICATION_ROUTE_LIMIT_REACHED",))
        if application["target"] == "REAL":
            current = _route_check_snapshot(connection, application, job, profile, intent)
            if isinstance(current, Decision):
                return current
            if probe is None and current is not None:
                return current
            if probe is not None:
                if current is None or current.input_sha256 != probe.input_sha256:
                    _record_route_check(store, connection, application_id, probe,
                                        status="STALE", reason="APPLICATION_ROUTE_CHANGED")
                    return Decision(False, ("APPLICATION_ROUTE_CHANGED",))
                if (probe.completed_monotonic is None
                        or time.monotonic() - probe.completed_monotonic > ROUTE_CHECK_TIMEOUT_SECONDS):
                    _record_route_check(store, connection, application_id, probe,
                                        status="STALE", reason="ROUTE_CHECK_EXPIRED")
                    return Decision(False, ("APPLICATION_ROUTE_CHECK_EXPIRED",))
                _record_route_check(store, connection, application_id, probe)
                if probe.result["status"] not in {
                        "UNRESOLVED", "RESOLVED_EMPLOYER_ROUTE", "RESOLVED_ATS_ROUTE"}:
                    return Decision(False, ("APPLICATION_ROUTE_DISCOVERY_BLOCKED",))
        elif probe is not None:
            return Decision(False, ("APPLICATION_ROUTE_CHANGED",))
        if check:
            check()
        # Route/evidence locks and final cancellation checks may outlive the
        # timestamp used for initial eligibility. Consent must still be valid
        # at consumption, including routes that needed no network probe.
        timestamp = _utc_now()
        if intent is not None and not intent["granted_at"] <= timestamp < intent["expires_at"]:
            return Decision(False, ("STALE_JOB_INTENT",))
        if application["target"] == "MOCK" and active_attempt_id is None:
            return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
        if active_attempt_id is not None and application["target"] == "MOCK":
            # The ordinary mock form needs its own exact two-stage structural
            # PASS at the last point before reservation/intent consumption.
            # Native fixture ATS execution has a different reviewed action and
            # must continue through its existing gate, never as classifier PASS.
            route = connection.execute(select(m.routes).where(
                m.routes.c.id == application["route_id"],
                m.routes.c.job_id == job["id"],
                m.routes.c.company_id == job["company_id"],
            ).with_for_update()).mappings().one_or_none()
            if route is None:
                return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
            from urllib.parse import urlsplit
            from services.applications.owned_ats_execution import native_route
            from services.applications.owned_ats_fixture import OwnedATSFixtureError
            try:
                parts = urlsplit(route.get("url", ""))
                route_origin = (f"{parts.scheme}://{parts.netloc}"
                                if parts.scheme and parts.netloc else "")
            except (TypeError, ValueError):
                route_origin = ""
            try:
                native = native_route(route, route_origin) if route_origin else None
            except OwnedATSFixtureError:
                return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
            from services.applications.form_classification_receipts import (
                has_current_mock_pass,
                has_current_native_review,
            )
            if native is not None:
                current_profile = store.profile(
                    application["profile_id"], application["profile_version"],
                    connection=connection)
                if not has_current_native_review(
                        connection, application, route, current_profile,
                        active_attempt_id, native,
                        minimum_field_confidence=policy.minimum_confidence):
                    return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
            else:
                if route.get("provider") != "mock-ats":
                    return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
                preflight = _latest_audit(
                    connection, application["id"], "APPLICATION_QUESTION_PREFLIGHT")
                preflight_payload = preflight["payload"] if preflight is not None else None
                if not isinstance(preflight_payload, dict):
                    return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
                from services.applications.form_classification_receipts import (
                    _MOCK_STAGE_IDENTITIES,
                    _preflight_field_confidence_acceptable,
                )
                if not _preflight_field_confidence_acceptable(
                    preflight_payload,
                    expected_identities=_MOCK_STAGE_IDENTITIES,
                    minimum_confidence=policy.minimum_confidence,
                ):
                    return Decision(False, ("FIELD_CLASSIFICATION_CONFIDENCE_BELOW_THRESHOLD",))
                if not has_current_mock_pass(
                        connection, application, route, active_attempt_id,
                        minimum_field_confidence=policy.minimum_confidence):
                    return Decision(False, ("APPLICATION_FORM_CLASSIFICATION_REQUIRED",))
            # MOCK is a synthetic execution target, but the same current
            # document, verified-fact and resolved-question gates still apply.
            quality_approved, facts_verified, sensitive_answers_approved = (
                _validated_materials(connection, application))
            material_reasons = tuple(reason for failed, reason in (
                (not quality_approved, "QUALITY_REVIEW_REQUIRED"),
                (not facts_verified, "UNVERIFIED_FACTS"),
                (not sensitive_answers_approved, "SENSITIVE_REVIEW_REQUIRED"),
            ) if failed)
            if material_reasons:
                return Decision(False, material_reasons)
        if (application["state"] != "READY_TO_SUBMIT"
                or not is_transition_allowed(application["state"], "SUBMITTING")):
            return Decision(False, ("SUBMISSION_ALREADY_CLAIMED",))
        if intent is not None and not _consume_intent(
                connection, intent, application, timestamp):
            return Decision(False, ("JOB_INTENT_ALREADY_CONSUMED",))
        changed = connection.execute(update(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.state == "READY_TO_SUBMIT",
        ).values(state="SUBMITTING", submitted_at=now(),
                 trace=[*application["trace"], "SUBMIT"]))
        if changed.rowcount != 1:
            return Decision(False, ("SUBMISSION_ALREADY_CLAIMED",))
        receipt = {
            "provider": "mock-ats" if application["target"] == "MOCK"
            else "live-admission",
            "schema_version": (_ROUTE_LIMIT_RECEIPT_SCHEMA
                                if active_attempt_id is not None
                                else 1),
            "profile_id": application["profile_id"],
            "job_id": job["id"],
            "route_id": application["route_id"],
            "route_key_sha256": route_digest,
        }
        if active_attempt_id is not None:
            receipt["attempt_id"] = active_attempt_id
        store._audit(connection, application_id, "SUBMITTING", receipt)
        return decision
