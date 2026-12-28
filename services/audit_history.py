"""Safe, profile-scoped summaries of append-only audit history."""

from datetime import datetime, timedelta, timezone
import re

from sqlalchemy import TIMESTAMP, and_, case, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.sql import Executable

from packages.persistence import models as m
from packages.persistence.store import identity, now


def history_timestamp(value) -> datetime | None:
    """Parse a stored ISO timestamp for truthful chronological ordering."""
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def history_order_key(timestamp, event_id) -> tuple:
    """Order recorded history by parsed UTC instant then stable event ID.

    Undated or malformed timestamps sort before dated events in oldest-first
    listings and after dated events in newest-first listings, with ties broken
    by the stable event ID rather than raw timestamp text.
    """
    parsed = history_timestamp(timestamp)
    if parsed is None:
        return (0, datetime.min.replace(tzinfo=timezone.utc), event_id)
    return (1, parsed, event_id)


_HISTORY_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_HISTORY_SQL_FUNCTION = "mjobs_history_epoch_microseconds"
_HISTORY_TZ_SUFFIX = (
    r"(?:Z|[+-][0-9]{2}(?::[0-9]{2}(?::[0-9]{2})?|[0-9]{2}(?:[0-9]{2})?)?)$"
)


def _history_epoch_microseconds(value):
    parsed = history_timestamp(value)
    if parsed is None:
        return None
    return (parsed - _HISTORY_EPOCH) // timedelta(microseconds=1)


def _history_key_expression(connection):
    """Build a dialect expression matching history_order_key parsed ordering."""
    timestamp = m.audit.c.timestamp
    if connection.dialect.name == "sqlite":
        raw = connection.connection.driver_connection
        raw.create_function(
            _HISTORY_SQL_FUNCTION, 1, _history_epoch_microseconds, deterministic=True)
        return getattr(func, _HISTORY_SQL_FUNCTION)(timestamp)
    if connection.dialect.name == "postgresql":
        truncated = func.regexp_replace(
            timestamp, r"(\.[0-9]{6})[0-9]+", r"\1")
        normalized = case(
            (truncated.op("~")(r"[+-][0-9]{6}$"),
             func.regexp_replace(
                 truncated, r"([+-][0-9]{2})([0-9]{2})([0-9]{2})$",
                 r"\1:\2:\3")),
            (truncated.op("~")(r"[+-][0-9]{4}$"),
             func.regexp_replace(
                 truncated, r"([+-][0-9]{2})([0-9]{2})$",
                 r"\1:\2")),
            else_=truncated,
        )
        parsed = case(
            (func.pg_input_is_valid(normalized, literal("timestamptz")),
             cast(normalized, TIMESTAMP(timezone=True))),
            else_=None,
        )
        min_instant = literal(
            datetime(1, 1, 1, tzinfo=timezone.utc),
            type_=TIMESTAMP(timezone=True),
        )
        max_instant = literal(
            datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
            type_=TIMESTAMP(timezone=True),
        )
        valid = and_(
            timestamp.op("~")(_HISTORY_TZ_SUFFIX),
            parsed.is_not(None),
            parsed >= min_instant,
            parsed <= max_instant,
        )
        return case(
            (valid, parsed),
            else_=None,
        )
    raise ValueError("Unsupported persistence backend")


def _bounded_audit_rows(connection, where_clause, limit, history_key):
    """Yield parsed-order audit rows in bounded pages without full materialization."""
    key_is_unknown = history_key.is_(None)
    base = select(
        m.audit.c.id, m.audit.c.entity_id, m.audit.c.action,
        m.audit.c.timestamp, m.audit.c.payload,
        history_key.label("history_key"),
    ).where(where_clause)
    page_size = max(1, limit)
    last_key = None
    last_id = None
    while True:
        page = base.order_by(
            case((key_is_unknown, 1), else_=0),
            history_key.desc(),
            m.audit.c.id.desc(),
        ).limit(page_size)
        if last_id is not None:
            if last_key is None:
                page = page.where(and_(key_is_unknown, m.audit.c.id < last_id))
            else:
                page = page.where(or_(
                    key_is_unknown,
                    history_key < last_key,
                    and_(history_key == last_key, m.audit.c.id < last_id),
                ))
        rows = connection.execute(page).mappings().all()
        if not rows:
            return
        yield from rows
        if len(rows) < page_size:
            return
        last_key = rows[-1]["history_key"]
        last_id = rows[-1]["id"]


_PROFILE_EVENTS = {
    "PROFILE_SAVED": ("PROFILE_UPDATED", "Profile details updated"),
    "MATCHES_RECALCULATED": ("MATCHING_REFRESHED", "Profile matching refreshed"),
    "JOB_DISCOVERED": ("JOB_DISCOVERED", "Job added to this profile's search"),
    "JOB_MERGED": ("JOB_MERGED", "New source posting attached to an existing job"),
    "MATCH_SCORED": ("MATCH_SCORED", "Job match scored"),
    "SETTING_CHANGED": ("SETTING_CHANGED", "A profile setting changed"),
    "APPLICATION_QUEUED": ("APPLICATION_QUEUED", "Application preparation queued"),
    "APPLICATION_STARTED": ("APPLICATION_STARTED", "Application preparation started"),
    "APPLICATION_FAILED": ("APPLICATION_FAILED", "Application preparation failed"),
    "COMPANY_DISCOVERED": ("COMPANY_DISCOVERED", "Company discovered for this profile"),
    "COMPANY_SOURCE_ENROLLED": ("COMPANY_SOURCE_ENROLLED", "Company job source enrolled"),
}
_APPLICATION_PREPARATION_EVENTS = {
    "APPLICATION_QUEUED", "APPLICATION_STARTED", "APPLICATION_FAILED",
}
_COMPANY_EVENTS = {"COMPANY_DISCOVERED", "COMPANY_SOURCE_ENROLLED"}
_FEEDBACK_EVENTS = {"MATCH_FEEDBACK", "MATCH_PREFERENCE_APPLIED"}
_FEEDBACK_SUMMARIES = {
    "GOOD_MATCH": "Match feedback recorded: good match",
    "BAD_MATCH": "Match feedback recorded: bad match",
    "TOO_SENIOR": "Match feedback recorded: too senior",
    "WRONG_TECHNOLOGY": "Match feedback recorded: wrong technology",
    "WRONG_LOCATION": "Match feedback recorded: wrong location",
    "BAD_SALARY": "Match feedback recorded: bad salary",
    "BAD_COMPANY": "Match feedback recorded: bad company",
    "NOT_INTERESTED": "Match feedback recorded: not interested",
}
_FEEDBACK_DIMENSION_LABELS = {
    "overall": "overall match",
    "overall_fit": "overall match",
    "seniority": "seniority",
    "technology": "technology",
    "location": "location",
    "salary": "salary",
    "company": "company",
}
_FEEDBACK_DIRECTION_LABELS = {
    "INCREASE": "more weight on",
    "DECREASE": "less weight on",
}
_DOCUMENT_EVENTS = {
    "resume": ("RESUME_GENERATED", "Resume prepared", "RESUME"),
    "cover-letter": ("COVER_LETTER_GENERATED", "Cover letter prepared", "COVER_LETTER"),
}
# Labels are persisted external/user input. Withhold the complete label when
# it contains a recognized credential marker or URL, rather than guessing how
# far a quoted/multiline secret extends. Unmarked arbitrary secrets are outside
# this bounded filter's detection contract.
_PRIVATE_LABEL = re.compile(
    r"(?<![A-Za-z0-9])(?:api[-_ ]?key|access[-_ ]?key|private[-_ ]?key|client[-_ ]?secret|"
    r"access[-_ ]?token|refresh[-_ ]?token|password|passcode|"
    r"secret|credential|token|session|cookie|authorization)(?:[-_ ](?:id|value))?[\"']?\s*[:=]|"
    r"\b(?:Bearer|Basic)\s+\S+|https?://",
    re.IGNORECASE,
)
_APPLICATION_EVENTS = {
    "APPLICATION_SUBMITTED": ("APPLICATION_SUBMITTED", "Application submitted to the local mock ATS"),
    "APPLICATION_QUEUED": ("APPLICATION_QUEUED", "Application preparation queued"),
    "QUEUED": ("APPLICATION_QUEUED", "Application preparation queued"),
    "STARTED": ("APPLICATION_STARTED", "Application preparation started"),
    "FAILED": ("APPLICATION_FAILED", "Application preparation failed"),
    "CONFIRMED": ("APPLICATION_CONFIRMED", "Application outcome confirmed"),
    "APPLICATION_PIPELINE_STATUS": ("APPLICATION_STATUS_REPORTED", "Application status reported by you"),
    "APPLICATION_NOTE": ("APPLICATION_NOTE_ADDED", "Application note added"),
    "EXTERNAL_APPLICATION_REPORTED": ("APPLICATION_REPORTED", "You reported applying outside MJobs"),
    "APPLICATION_ANSWERS_EXPORTED": ("APPLICATION_ANSWERS_EXPORTED", "Reviewed answers exported"),
    "APPLICATION_CONFIRMATION_CHECKED_V1": (
        "APPLICATION_CONFIRMATION_CHECKED", "Application confirmation checked",
    ),
    "RESUME_OUTCOME_BINDING_CORRECTED": (
        "RESUME_OUTCOME_CORRECTED", "Resume version report corrected",
    ),
    "RESUME_OUTCOME_BINDING_RETRACTED": (
        "RESUME_OUTCOME_RETRACTED", "Resume version report retracted",
    ),
    "RESUME_OUTCOME_EVENT_CORRECTED": (
        "RESUME_OUTCOME_CORRECTED", "Reported outcome corrected",
    ),
    "RESUME_OUTCOME_EVENT_RETRACTED": (
        "RESUME_OUTCOME_RETRACTED", "Reported outcome retracted",
    ),
}

_CONFIRMATION_CHECK_SUMMARIES = {
    "CONFIRMED": "Confirmation check found a confirmed application",
    "NO_VERIFIED_RECEIPT": "Confirmation check found no verified receipt",
    "CHECK_UNAVAILABLE": "Confirmation check was unavailable",
}


def record_mock_application_submitted(store, application_id: str) -> None:
    """Record a completed local mock submit click once, without implying receipt."""
    with store.engine.begin() as connection:
        application = connection.execute(select(
            m.applications.c.id, m.applications.c.profile_id, m.applications.c.target,
        ).where(m.applications.c.id == application_id).with_for_update()).mappings().one()
        if application["target"] != "MOCK":
            raise ValueError("Submission history is restricted to the local mock ATS")
        action = "APPLICATION_SUBMITTED"
        event_id = identity("application-audit", application["profile_id"],
                            application_id, action)
        values = {"id": event_id, "entity_id": application_id,
                  "action": action, "payload": snapshot_application_audit_payload(
                      connection, application_id, action, {}), "timestamp": now()}
        dialect = connection.dialect.name
        statement: Executable
        if dialect == "sqlite":
            statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
                index_elements=[m.audit.c.id])
        elif dialect == "postgresql":
            statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
                index_elements=[m.audit.c.id])
        else:
            if connection.execute(select(m.audit.c.id).where(
                    m.audit.c.id == event_id)).first() is not None:
                return
            statement = m.audit.insert().values(**values)
        connection.execute(statement)


def record_job_discovered(connection, profile_id: str, job_id: str,
                          profile_version: str | None = None) -> bool | None:
    if profile_version is None:
        _append_once(connection, profile_id, "JOB_DISCOVERED", job_id,
                     {"job_id": job_id})
        return None
    # Source imports can finish with an older profile snapshot after a user edit.
    # Guard the append in the INSERT statement itself, without taking a profile
    # lock after source/company/job locks and creating an inverted lock order.
    action = "JOB_DISCOVERED"
    event_id = identity("profile-audit", action, profile_id, job_id, "")
    payload = _snapshot_payload(connection, action, {"job_id": job_id})
    values = select(
        literal(event_id), literal(profile_id), literal(action),
        literal(payload, type_=m.audit.c.payload.type), literal(now()),
    ).select_from(m.profiles).where(
        m.profiles.c.id == profile_id,
        m.profiles.c.version == profile_version,
    )
    columns = [m.audit.c.id, m.audit.c.entity_id, m.audit.c.action,
               m.audit.c.payload, m.audit.c.timestamp]
    dialect = connection.dialect.name
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).from_select(columns, values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).from_select(columns, values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    else:
        current_version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile_id)).scalar_one_or_none()
        if current_version != profile_version:
            return False
        _append_once(connection, profile_id, action, job_id, {"job_id": job_id})
        return True
    result = connection.execute(statement)
    return result.rowcount > 0


def record_job_merged(connection, profile_id: str, job_id: str, posting_id: str) -> None:
    """Record a newly attached source posting without exposing its source payload."""
    _append_profile_event(connection, "JOB_MERGED", profile_id, posting_id,
                          {"job_id": job_id})


def record_match_scored(connection, profile_id: str, job_id: str,
                        profile_version: str) -> None:
    _append_once(connection, profile_id, "MATCH_SCORED", job_id,
                 {"job_id": job_id, "profile_version": profile_version},
                 profile_version=profile_version)


def record_application_preparation_event(connection, action: str, profile_id: str,
                                         job_id: str, operation_id: str,
                                         attempt: int = 0) -> None:
    """Append an idempotent, profile-owned preparation lifecycle summary."""
    if action not in _APPLICATION_PREPARATION_EVENTS:
        raise ValueError("Unsupported application preparation audit action")
    event_id = identity("profile-audit", action, profile_id, job_id,
                        operation_id, attempt)
    values = {"id": event_id, "entity_id": profile_id, "action": action,
              "payload": _snapshot_payload(connection, action,
                  {"job_id": job_id, "operation_id": operation_id, "attempt": attempt}),
              "timestamp": now()}
    dialect = connection.dialect.name
    statement: Executable
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    else:
        if connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == event_id)).first() is not None:
            return
        statement = m.audit.insert().values(**values)
    connection.execute(statement)


def record_company_discovered(connection, profile_id: str, company_id: str) -> None:
    _append_profile_event(connection, "COMPANY_DISCOVERED", profile_id,
                          company_id, {"company_id": company_id})


def record_company_source_enrolled(connection, profile_id: str, company_id: str,
                                   company_source_id: str) -> None:
    _append_profile_event(connection, "COMPANY_SOURCE_ENROLLED", profile_id,
                          company_source_id, {"company_id": company_id,
                                              "company_source_id": company_source_id})


def _append_profile_event(connection, action: str, profile_id: str,
                          stable_subject_id: str, payload: dict) -> None:
    event_id = identity("profile-audit", action, profile_id, stable_subject_id)
    values = {"id": event_id, "entity_id": profile_id, "action": action,
              "payload": _snapshot_payload(connection, action, payload), "timestamp": now()}
    dialect = connection.dialect.name
    statement: Executable
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    else:
        if connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == event_id)).first() is not None:
            return
        statement = m.audit.insert().values(**values)
    connection.execute(statement)


def _append_once(connection, profile_id: str, action: str, job_id: str,
                 payload: dict, profile_version: str = "") -> None:
    event_id = identity("profile-audit", action, profile_id, job_id, profile_version)
    values = {"id": event_id, "entity_id": profile_id, "action": action,
              "payload": _snapshot_payload(connection, action, payload), "timestamp": now()}
    dialect = connection.dialect.name
    statement: Executable
    if dialect == "sqlite":
        statement = sqlite_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    elif dialect == "postgresql":
        statement = postgres_insert(m.audit).values(**values).on_conflict_do_nothing(
            index_elements=[m.audit.c.id])
    else:
        if connection.execute(select(m.audit.c.id).where(
                m.audit.c.id == event_id)).first() is not None:
            return
        statement = m.audit.insert().values(**values)
    connection.execute(statement)


def job_subject_snapshot(connection, job_id: str) -> dict:
    """Capture bounded, sanitized job labels inside the event transaction."""
    job = connection.execute(select(m.jobs.c.title, m.companies.c.name).select_from(
        m.jobs.join(m.companies, m.jobs.c.company_id == m.companies.c.id)).where(
        m.jobs.c.id == job_id)).first()
    subject, company = job if job else (None, None)
    return {
        "subject": _display_label(subject, "Details withheld"),
        "company": _display_label(company, ""),
    }


def _snapshot_payload(connection, action: str, payload: dict) -> dict:
    """Capture only safe labels in the same transaction as their audit event."""
    if action in _COMPANY_EVENTS:
        subject = connection.execute(select(m.companies.c.name).where(
            m.companies.c.id == payload["company_id"])).scalar_one_or_none()
        company: str | None = ""
    elif action in {"JOB_DISCOVERED", "JOB_MERGED", "MATCH_SCORED",
                    *_APPLICATION_PREPARATION_EVENTS}:
        return {**payload, "subject_snapshot": job_subject_snapshot(
            connection, payload["job_id"])}
    else:
        return payload
    return {**payload, "subject_snapshot": {
        "subject": _display_label(subject, "Details withheld"),
        "company": _display_label(company, ""),
    }}


def _historical_labels(payload) -> tuple[str, str]:
    if not isinstance(payload, dict):
        return "Details withheld", ""
    if "subject_snapshot" not in payload:
        # Current entity names cannot establish a historical event's labels.
        return "Historical details not recorded", ""
    snapshot = payload["subject_snapshot"]
    if (not isinstance(snapshot, dict) or set(snapshot) != {"subject", "company"}
            or any(not isinstance(value, str) or len(value) > 500
                   for value in snapshot.values())):
        return "Details withheld", ""
    return (_display_label(snapshot["subject"], "Details withheld"),
            _display_label(snapshot["company"], ""))


def snapshot_application_audit_payload(connection, application_id: str,
                                       action: str, payload: dict) -> dict:
    """Capture safe display labels and ownership in the event's transaction."""
    if action not in {*_APPLICATION_EVENTS, "DOCUMENTS_PREPARED"}:
        return payload
    application = connection.execute(select(m.applications).where(
        m.applications.c.id == application_id)).mappings().one()
    labels = _snapshot_payload(connection, "JOB_DISCOVERED",
                               {"job_id": application["job_id"]})["subject_snapshot"]
    return {**payload, "subject_snapshot": labels, "application_context": {
        "profile_id": application["profile_id"],
        "application_id": application_id,
        "target": application["target"],
    }}


def _application_context(row, profile_id, applications, tracking_entities, owners):
    payload = row["payload"]
    if isinstance(payload, dict) and "application_context" in payload:
        context = payload["application_context"]
        if (not isinstance(context, dict)
                or set(context) != {"profile_id", "application_id", "target"}
                or any(not isinstance(v, str) or not v or len(v) > 128
                       for v in context.values())
                or context["profile_id"] != profile_id
                or context["target"] not in {"MOCK", "REAL", "EXTERNAL_REPORTED"}):
            return None
        application_id = context["application_id"]
        if row["entity_id"] not in {application_id, identity(
                "application-tracking", profile_id, application_id)}:
            return None
        # An extant application also proves ownership. Reject contradictory
        # stored context rather than reassigning history to another profile.
        if application_id in owners and owners[application_id] != profile_id:
            return None
        return context
    # Old rows have no retained owner: use current ownership only to find them,
    # never to infer the labels at the event timestamp.
    application_id = tracking_entities.get(row["entity_id"], row["entity_id"])
    return applications.get(application_id)


def list_audit_history(store, profile_id: str, limit: int = 100) -> dict:
    """Return a bounded timeline without exposing stored audit payloads."""
    store.profile(profile_id)
    limit = max(1, min(int(limit), 200))
    profile_events = []
    application_events = []
    with store.engine.connect() as connection:
        history_key = _history_key_expression(connection)
        profile_where = and_(
            m.audit.c.entity_id == profile_id,
            m.audit.c.action.in_([*_PROFILE_EVENTS, *_FEEDBACK_EVENTS]),
        )
        for row in _bounded_audit_rows(
                connection, profile_where, limit, history_key):
            if row["action"] in _FEEDBACK_EVENTS:
                feedback_event = _feedback_event(row)
                if feedback_event is not None:
                    profile_events.append(feedback_event)
            else:
                event_type, summary = _PROFILE_EVENTS[row["action"]]
                if row["action"] in {"JOB_DISCOVERED", "JOB_MERGED", "MATCH_SCORED",
                                      *_APPLICATION_PREPARATION_EVENTS, *_COMPANY_EVENTS}:
                    subject, company = _historical_labels(row["payload"])
                else:
                    subject, company = "Profile", ""
                profile_events.append(
                    _event(row, event_type, summary, subject, company))
            if len(profile_events) >= limit:
                break

        application_rows = connection.execute(select(
            m.applications.c.id, m.applications.c.target,
        ).where(
            m.applications.c.profile_id == profile_id,
        ).order_by(m.applications.c.created_at.desc()).limit(200)).mappings().all()
        applications = {row["id"]: row for row in application_rows}
        tracking_entities = {
            identity("application-tracking", profile_id, application_id): application_id
            for application_id in applications
        }
        application_where = and_(
            or_(
                m.audit.c.entity_id.in_([*applications, *tracking_entities]),
                m.audit.c.payload["application_context"]["profile_id"].as_string() == profile_id,
            ),
            m.audit.c.action.in_([*_APPLICATION_EVENTS, "DOCUMENTS_PREPARED"]),
        )
        owners = {}
        owner_cache = {}
        for row in _bounded_audit_rows(
                connection, application_where, limit, history_key):
            payload = row["payload"]
            context = (payload.get("application_context")
                       if isinstance(payload, dict) else None)
            if isinstance(context, dict):
                context_application_id = context.get("application_id")
                if isinstance(context_application_id, str):
                    if context_application_id not in owner_cache:
                        owner_cache[context_application_id] = connection.execute(
                            select(m.applications.c.profile_id).where(
                                m.applications.c.id == context_application_id)
                        ).scalar_one_or_none()
                    owner = owner_cache.get(context_application_id)
                    if owner is not None:
                        owners[context_application_id] = owner
            application = _application_context(
                row, profile_id, applications, tracking_entities, owners)
            if application is None:
                continue
            # Expose only the identity already admitted by the ownership check.
            # Legacy rows may use their current owned application, never labels.
            application_id = application.get("application_id", application.get("id"))
            action = row["action"]
            subject, company = _historical_labels(payload)
            mapped = _APPLICATION_EVENTS.get(action)
            if action == "DOCUMENTS_PREPARED":
                kinds = payload.get("document_kinds") if isinstance(payload, dict) else None
                if (isinstance(kinds, list) and 0 < len(kinds) <= len(_DOCUMENT_EVENTS)
                        and all(isinstance(kind, str) and kind in _DOCUMENT_EVENTS for kind in kinds)):
                    for kind in sorted(set(kinds)):
                        event_type, summary, suffix = _DOCUMENT_EVENTS[kind]
                        application_events.append(_event(
                            row, event_type, summary, subject, company, suffix,
                            application_id=application_id))
                else:
                    # Older rows did not record kinds. Current artifacts cannot
                    # establish what was generated at a historical timestamp.
                    detail = ("not recorded" if isinstance(payload, dict)
                              and "document_kinds" not in payload else "unavailable")
                    application_events.append(_event(
                        row, "DOCUMENTS_PREPARED",
                        f"Documents prepared (document types {detail})",
                        subject, company, application_id=application_id))
            elif mapped:
                event_type, summary = mapped
                if action == "CONFIRMED" and application["target"] == "MOCK":
                    summary = "Fictional mock application outcome confirmed"
                elif action == "CONFIRMED":
                    # A persisted state alone is not evidence of employer receipt.
                    continue
                elif action == "APPLICATION_CONFIRMATION_CHECKED_V1":
                    result = payload.get("result") if isinstance(payload, dict) else None
                    status = result.get("status") if isinstance(result, dict) else None
                    if isinstance(status, str):
                        summary = _CONFIRMATION_CHECK_SUMMARIES.get(status, summary)
                application_events.append(_event(
                    row, event_type, summary, subject, company,
                    application_id=application_id))
            if len(application_events) >= limit:
                break

    events = profile_events + application_events
    events.sort(key=lambda event: history_order_key(
        event["timestamp"], event["id"]), reverse=True)
    return {"profile_id": profile_id, "events": events[:limit]}


def _event(row, event_type: str, summary: str, subject: str, company: str,
           event_suffix: str = "", *, application_id: str | None = None) -> dict:
    timestamp = row["timestamp"] if isinstance(row["timestamp"], str) else ""
    event = {
        "id": f"{row['id']}:{event_suffix}" if event_suffix else row["id"],
        "type": event_type,
        "summary": summary,
        "subject": _display_label(subject, "Details withheld"),
        "company": _display_label(company, ""),
        "timestamp": timestamp,
    }
    if (isinstance(application_id, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", application_id)
            and not _PRIVATE_LABEL.search(application_id)):
        event["application_id"] = application_id
    return event


def _feedback_event(row) -> dict | None:
    """Read one profile-owned learning event without trusting its payload text."""
    payload = row["payload"]
    if not isinstance(payload, dict):
        return None
    action = row["action"]
    if action == "MATCH_FEEDBACK":
        category = payload.get("category")
        if not isinstance(category, str) or category not in _FEEDBACK_SUMMARIES:
            return None
        summary = _FEEDBACK_SUMMARIES[category]
    elif action == "MATCH_PREFERENCE_APPLIED":
        dimension = payload.get("dimension")
        direction = payload.get("direction")
        dimension_label = (_FEEDBACK_DIMENSION_LABELS.get(dimension)
                           if isinstance(dimension, str) else None)
        if dimension_label is None or not isinstance(direction, str) \
                or direction not in _FEEDBACK_DIRECTION_LABELS:
            return None
        summary = (
            f"Reviewed preference applied: {_FEEDBACK_DIRECTION_LABELS[direction]} "
            f"{dimension_label}"
        )
    else:
        return None
    subject, company = _historical_labels(payload)
    return _event(row, action, summary, subject, company)


def _display_label(value, fallback: str) -> str:
    if not isinstance(value, str) or len(value) > 500 or _PRIVATE_LABEL.search(value):
        return fallback
    return value
