"""Durable, profile-scoped job task lifecycle in append-only audit history."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert


TASK_ACTIONS = ("JOB_TASK_CREATED", "JOB_TASK_EDITED", "JOB_TASK_SNOOZED",
                "JOB_TASK_COMPLETED", "JOB_TASK_CANCELLED", "JOB_TASK_REMINDER_QUEUED",
                "JOB_TASK_REMINDER_ACKNOWLEDGED")
TASK_ENTITY_PREFIX = "job-task-list"
_UNSET = object()


def _task_entity(profile_id: str, job_id: str) -> str:
    return identity(TASK_ENTITY_PREFIX, profile_id, job_id)


def _resolve_local(value: str, timezone_name: str, fold: int | None = None) -> tuple[str, int]:
    """Resolve an ISO local datetime without silently guessing DST gaps or folds."""
    if (not isinstance(value, str) or len(value) > 64
            or not any(separator in value for separator in ("T", "t"))):
        raise ValueError("Due time must be a local ISO datetime")
    if (not isinstance(timezone_name, str) or not timezone_name
            or len(timezone_name) > 128
            or (fold is not None and (type(fold) is not int or fold not in (0, 1)))):
        raise ValueError("Due time and IANA timezone are invalid")
    try:
        local = datetime.fromisoformat(value)
        zone = ZoneInfo(timezone_name)
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        raise ValueError("Due time and IANA timezone are invalid") from None
    if local.tzinfo is not None:
        raise ValueError("Due time must be local and use the separate IANA timezone field")

    candidates = []
    for candidate_fold in (0, 1):
        aware = local.replace(tzinfo=zone, fold=candidate_fold)
        round_trip = aware.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if round_trip == local:
            candidates.append((candidate_fold, aware))
    if not candidates:
        raise ValueError("Due time falls in a daylight-saving time gap")
    ambiguous = len(candidates) == 2 and candidates[0][1].utcoffset() != candidates[1][1].utcoffset()
    if ambiguous and fold not in (0, 1):
        raise ValueError("Due time is ambiguous; choose fold 0 or 1")
    resolved_fold = fold if ambiguous else candidates[0][0]
    aware = next(item for item_fold, item in candidates if item_fold == resolved_fold)
    return aware.astimezone(timezone.utc).isoformat(), resolved_fold


def _normalize_task(title: str, due_local: str, timezone_name: str,
                    fold: int | None = None, application_id: str | None = None) -> dict:
    title = title.strip() if isinstance(title, str) else ""
    if not title or len(title) > 200:
        raise ValueError("Task title must contain 1 to 200 characters")
    if application_id is not None and (
            not isinstance(application_id, str) or not application_id.strip()
            or application_id != application_id.strip() or len(application_id) > 200):
        raise ValueError("Application identifier is invalid")
    due_at, resolved_fold = _resolve_local(due_local, timezone_name, fold)
    return {"title": title, "due_local": due_local, "timezone": timezone_name,
            "fold": resolved_fold, "due_at": due_at, "application_id": application_id}


def _event_rows(store, profile_id: str, job_id: str, *, connection=None,
                authorize=None):
    entity = _task_entity(profile_id, job_id)
    if connection is None:
        with store.engine.connect() as owned_connection:
            rows = list(owned_connection.execute(select(m.audit).where(
                m.audit.c.entity_id == entity,
                m.audit.c.action.in_(TASK_ACTIONS),
            )).mappings())
    else:
        _authorize_job(connection, profile_id, job_id, authorize)
        rows = list(connection.execute(select(m.audit).where(
            m.audit.c.entity_id == entity,
            m.audit.c.action.in_(TASK_ACTIONS),
        )).mappings())
    return entity, sorted(rows, key=lambda row: (
        row["payload"].get("sequence", 0), row["timestamp"], row["id"]))


def _authorize_job(connection, profile_id: str, job_id: str, authorize) -> None:
    if authorize is None:
        return
    if not callable(authorize) or authorize(connection, profile_id, job_id) is not True:
        raise PermissionError("Job task authority is unavailable")


def _authorize_application(connection, profile_id: str, job_id: str,
                           application_id: str | None, authorize) -> None:
    """An explicit application link must be authorized by an owned application; fail closed."""
    if application_id is None:
        return
    if not callable(authorize) or authorize(
            connection, profile_id, job_id, application_id) is not True:
        raise PermissionError("Application task authority is unavailable")


def _authorize_application_links(connection, profile_id: str, job_id: str,
                                  links, authorize) -> None:
    seen = set()
    for link in links:
        if link is None or link in seen:
            continue
        seen.add(link)
        _authorize_application(connection, profile_id, job_id, link, authorize)


def _payload_matches(payload: dict, expected: dict) -> bool:
    """Compare a stored event, treating legacy tasks as job-only (no application link)."""
    for key, value in expected.items():
        stored = payload.get(key)
        if key == "task" and isinstance(stored, dict) and isinstance(value, dict):
            stored = {**stored, "application_id": stored.get("application_id")}
        if stored != value:
            return False
    return True


def _project(rows) -> list[dict]:
    tasks: dict[str, dict] = {}
    for row in rows:
        payload = row["payload"]
        task_id = payload["task_id"]
        task = tasks.get(task_id)
        if row["action"] == "JOB_TASK_CREATED":
            task = {"id": task_id, **payload["task"],
                    "application_id": payload["task"].get("application_id"),
                    "status": "OPEN",
                    "snoozed_until": None, "reminder_generation": 1,
                    "completion_history": [], "history": []}
            tasks[task_id] = task
            event = {"type": "created", "timestamp": row["timestamp"],
                     "sequence": payload["sequence"]}
        elif task is None:
            continue
        elif row["action"] == "JOB_TASK_EDITED":
            due_fields = ("due_at", "due_local", "timezone", "fold")
            schedule_changed = any(task.get(key) != payload["task"].get(key)
                                   for key in due_fields)
            task.update(payload["task"])
            if schedule_changed:
                task["snoozed_until"] = None
                task["reminder_generation"] += 1
            event = {"type": "edited", "timestamp": row["timestamp"],
                     "sequence": payload["sequence"]}
        elif row["action"] == "JOB_TASK_SNOOZED":
            task["snoozed_until"] = payload["snoozed_until"]
            task["snoozed_local"] = payload["snoozed_local"]
            task["snoozed_timezone"] = payload["snoozed_timezone"]
            task["snooze_fold"] = payload["snooze_fold"]
            task["reminder_generation"] += 1
            event = {"type": "snoozed", "until": payload["snoozed_until"],
                     "timestamp": row["timestamp"], "sequence": payload["sequence"]}
        elif row["action"] == "JOB_TASK_COMPLETED":
            task["status"] = "COMPLETED"
            completion = {"timestamp": row["timestamp"],
                          "sequence": payload["sequence"]}
            task["completion_history"].append(completion)
            event = {"type": "completed", **completion}
        elif row["action"] == "JOB_TASK_CANCELLED":
            task["status"] = "CANCELLED"
            event = {"type": "cancelled", "timestamp": row["timestamp"],
                     "sequence": payload["sequence"]}
        else:
            continue
        task["history"].append(event)
        task["sequence"] = payload["sequence"]
    return sorted(tasks.values(), key=lambda item: (item["due_at"], item["id"]))


def list_job_tasks(store, profile_id: str, job_id: str, *, connection=None,
                   authorize=None) -> list[dict]:
    if connection is None:
        store.profile(profile_id)
        store.job(job_id)
    _, rows = _event_rows(store, profile_id, job_id, connection=connection,
                          authorize=authorize)
    return _project(rows)


def _append(store, profile_id: str, job_id: str, task_id: str,
            request_id: str, action: str, values: dict, authorize=None,
            validate=None, *, application_id: str | None = None,
            existing_application_id: str | None = None,
            authorize_application=None) -> None:
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError("Request identifier is required")
    store.profile(profile_id)
    store.job(job_id)
    entity = _task_entity(profile_id, job_id)
    event_id = identity("job-task-event", profile_id, job_id, request_id)
    expected = {"profile_id": profile_id, "job_id": job_id,
                "task_id": task_id, **values}
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id).with_for_update()).one()
        _authorize_job(connection, profile_id, job_id, authorize)
        _authorize_application_links(
            connection, profile_id, job_id,
            (existing_application_id, application_id), authorize_application)
        existing = connection.execute(select(m.audit).where(
            m.audit.c.id == event_id)).mappings().one_or_none()
        if existing is not None:
            payload = existing["payload"]
            if (existing["entity_id"] != entity or existing["action"] != action
                    or not _payload_matches(payload, expected)):
                raise ValueError("Task request identifier was already used for different content")
            return
        if validate is not None:
            validate(connection)
        prior = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == entity,
            m.audit.c.action.in_(TASK_ACTIONS),
        )).mappings())
        sequence = max((row["payload"].get("sequence", 0) for row in prior), default=0) + 1
        payload = {**expected, "sequence": sequence}
        upsert(connection, m.audit, {
            "id": event_id, "entity_id": entity, "action": action,
            "payload": payload, "timestamp": now(),
        })


def create_job_task(store, profile_id: str, job_id: str, title: str,
                    due_local: str, timezone_name: str, request_id: str,
                    fold: int | None = None, authorize=None, *,
                    application_id: str | None = None,
                    authorize_application=None) -> dict:
    task = _normalize_task(title, due_local, timezone_name, fold, application_id)
    task_id = identity("job-task", profile_id, job_id, request_id)
    _append(store, profile_id, job_id, task_id, request_id, "JOB_TASK_CREATED",
            {"task": task}, authorize, application_id=application_id,
            authorize_application=authorize_application)
    return next(item for item in list_job_tasks(store, profile_id, job_id)
                if item["id"] == task_id)


def _task_or_raise(store, profile_id: str, job_id: str, task_id: str, *,
                   connection=None) -> dict:
    task = next((item for item in list_job_tasks(store, profile_id, job_id,
                                                 connection=connection)
                 if item["id"] == task_id), None)
    if task is None:
        raise LookupError("Task not found")
    return task


def _require_open_task(store, profile_id: str, job_id: str, task_id: str, *,
                       connection=None) -> dict:
    task = _task_or_raise(store, profile_id, job_id, task_id, connection=connection)
    if task["status"] != "OPEN":
        raise ValueError("Completed tasks cannot be changed" if task["status"] == "COMPLETED"
                         else "Cancelled tasks cannot be changed")
    return task


def _open_task_validator(store, profile_id: str, job_id: str, task_id: str,
                         authorized_application_id: str | None,
                         authorize_application):
    """Re-check open state and any persisted link that differs from the authorized link."""
    def validate(connection):
        current = _require_open_task(store, profile_id, job_id, task_id,
                                     connection=connection)
        persisted_application = current.get("application_id")
        if (persisted_application is not None
                and persisted_application != authorized_application_id):
            _authorize_application(connection, profile_id, job_id,
                                   persisted_application, authorize_application)
        return current
    return validate


def edit_job_task(store, profile_id: str, job_id: str, task_id: str,
                  request_id: str, *, title: str | None = None,
                  due_local: str | None = None, timezone_name: str | None = None,
                  fold: int | None = None, authorize=None,
                  application_id: str | None | object = _UNSET,
                  authorize_application=None) -> dict:
    current = _require_open_task(store, profile_id, job_id, task_id)
    next_due_local = current["due_local"] if due_local is None else due_local
    next_timezone = current["timezone"] if timezone_name is None else timezone_name
    next_application = (current.get("application_id") if application_id is _UNSET
                        else application_id)
    schedule_changed = (next_due_local != current["due_local"]
                        or next_timezone != current["timezone"])
    updated = _normalize_task(
        current["title"] if title is None else title,
        next_due_local,
        next_timezone,
        fold if fold is not None else (None if schedule_changed else current["fold"]),
        next_application,
    )
    _append(store, profile_id, job_id, task_id, request_id, "JOB_TASK_EDITED",
            {"task": updated}, authorize,
            validate=_open_task_validator(
                store, profile_id, job_id, task_id, next_application,
                authorize_application),
            existing_application_id=current.get("application_id"),
            application_id=next_application,
            authorize_application=authorize_application)
    return next(item for item in list_job_tasks(store, profile_id, job_id)
                if item["id"] == task_id)


def snooze_job_task(store, profile_id: str, job_id: str, task_id: str,
                    until_local: str, timezone_name: str, request_id: str,
                    fold: int | None = None, authorize=None, *,
                    authorize_application=None) -> dict:
    task = _require_open_task(store, profile_id, job_id, task_id)
    until, resolved_fold = _resolve_local(until_local, timezone_name, fold)
    if until <= datetime.now(timezone.utc).isoformat():
        raise ValueError("Snooze time must be in the future")
    if until <= task["due_at"]:
        raise ValueError("Snooze time must be after the task due time")
    _append(store, profile_id, job_id, task_id, request_id, "JOB_TASK_SNOOZED",
            {"snoozed_until": until, "snoozed_local": until_local,
             "snoozed_timezone": timezone_name, "snooze_fold": resolved_fold}, authorize,
            validate=_open_task_validator(
                store, profile_id, job_id, task_id, task.get("application_id"),
                authorize_application),
            existing_application_id=task.get("application_id"),
            application_id=task.get("application_id"),
            authorize_application=authorize_application)
    return next(item for item in list_job_tasks(store, profile_id, job_id)
                if item["id"] == task_id)


def complete_job_task(store, profile_id: str, job_id: str, task_id: str,
                      request_id: str, authorize=None, *, authorize_application=None) -> dict:
    task = _task_or_raise(store, profile_id, job_id, task_id)
    _append(store, profile_id, job_id, task_id, request_id,
            "JOB_TASK_COMPLETED", {}, authorize,
            validate=_open_task_validator(
                store, profile_id, job_id, task_id, task.get("application_id"),
                authorize_application),
            existing_application_id=task.get("application_id"),
            application_id=task.get("application_id"),
            authorize_application=authorize_application)
    return next(item for item in list_job_tasks(store, profile_id, job_id)
                if item["id"] == task_id)


def cancel_job_task(store, profile_id: str, job_id: str, task_id: str,
                    request_id: str, authorize=None, *, authorize_application=None) -> dict:
    """Close a task without completing it; its history stays readable."""
    task = _task_or_raise(store, profile_id, job_id, task_id)
    _append(store, profile_id, job_id, task_id, request_id,
            "JOB_TASK_CANCELLED", {}, authorize,
            validate=_open_task_validator(
                store, profile_id, job_id, task_id, task.get("application_id"),
                authorize_application),
            existing_application_id=task.get("application_id"),
            application_id=task.get("application_id"),
            authorize_application=authorize_application)
    return next(item for item in list_job_tasks(store, profile_id, job_id)
                if item["id"] == task_id)


def _task_job_ids(connection, profile_id: str) -> list[str]:
    return list(connection.execute(select(
        m.audit.c.payload["job_id"].as_string()).where(
        m.audit.c.action == "JOB_TASK_CREATED",
        m.audit.c.payload["profile_id"].as_string() == profile_id,
    ).distinct()).scalars())


# Stale authority, a removed job or damaged history: each affects one job only.
_JOB_READ_ERRORS = (PermissionError, NoResultFound, KeyError, TypeError, ValueError)


def due_job_task_reminders(store, profile_id: str, *, at: datetime | None = None,
                           quiet_hours=None, connection=None, authorize=None,
                           unreadable: set | None = None) -> list[dict]:
    """Return due open tasks; optional notification quiet-hours policy delays them.

    When ``unreadable`` is given, a job that cannot be read is added to it and
    skipped so the other jobs are still returned. Without it the error is raised.
    """
    instant = datetime.now(timezone.utc) if at is None else at
    if instant.tzinfo is None:
        raise ValueError("Reminder scan time must include a timezone")
    instant = instant.astimezone(timezone.utc)
    if quiet_hours is not None and quiet_hours.enabled and quiet_hours.is_quiet(instant):
        return []
    if connection is None:
        store.profile(profile_id)
        with store.engine.connect() as owned_connection:
            jobs = _task_job_ids(owned_connection, profile_id)
    else:
        jobs = _task_job_ids(connection, profile_id)
    due = []
    for job_id in jobs:
        try:
            job_due = []
            for task in list_job_tasks(store, profile_id, job_id, connection=connection,
                                       authorize=authorize):
                if task["status"] != "OPEN":
                    continue
                reminder_at = task["snoozed_until"] or task["due_at"]
                if datetime.fromisoformat(reminder_at) <= instant:
                    generation = task["reminder_generation"]
                    job_due.append({"reminder_id": identity(
                                        "job-task-reminder", profile_id, task["id"],
                                        generation),
                                    "task_id": task["id"], "profile_id": profile_id,
                                    "job_id": job_id, "title": task["title"],
                                    "application_id": task.get("application_id"),
                                    "due_at": task["due_at"], "reminder_at": reminder_at,
                                    "sequence": generation})
        except _JOB_READ_ERRORS:
            if unreadable is None:
                raise
            unreadable.add(job_id)
            continue
        due.extend(job_due)
    return sorted(due, key=lambda item: (item["reminder_at"], item["task_id"]))


def queue_due_job_task_reminders(store, profile_id: str, *, at: datetime | None = None,
                                 quiet_hours=None, connection=None,
                                 authorize=None, unreadable: set | None = None) -> list[dict]:
    """Persist due reminders with stable IDs so scans and delivery retries deduplicate."""
    if connection is None:
        reminders = due_job_task_reminders(store, profile_id, at=at,
                                           quiet_hours=quiet_hours,
                                           unreadable=unreadable)
    else:
        reminders = due_job_task_reminders(
            store, profile_id, at=at, quiet_hours=quiet_hours,
            connection=connection, authorize=authorize, unreadable=unreadable)
    for reminder in reminders:
        try:
            if connection is None:
                _append_reminder_event(store, profile_id, reminder,
                                       "JOB_TASK_REMINDER_QUEUED")
            else:
                _append_reminder_event_connection(
                    connection, profile_id, reminder, "JOB_TASK_REMINDER_QUEUED",
                    authorize)
        except _JOB_READ_ERRORS:
            if unreadable is None:
                raise
            unreadable.add(reminder["job_id"])
    return pending_job_task_reminders(
        store, profile_id, connection=connection, authorize=authorize,
        unreadable=unreadable)


def pending_job_task_reminders(store, profile_id: str, *, connection=None,
                               authorize=None, unreadable: set | None = None) -> list[dict]:
    """Return queued, unacknowledged reminders; see ``due_job_task_reminders``."""
    if connection is None:
        store.profile(profile_id)
        with store.engine.connect() as owned_connection:
            job_ids = _task_job_ids(owned_connection, profile_id)
            rows = _reminder_rows(owned_connection, profile_id)
    else:
        job_ids = _task_job_ids(connection, profile_id)
        rows = _reminder_rows(connection, profile_id)
    failed = set() if unreadable is None else unreadable
    tasks_by_job = {}
    for job_id in job_ids:
        if job_id in failed:
            continue
        try:
            if connection is not None:
                _authorize_job(connection, profile_id, job_id, authorize)
            tasks_by_job[job_id] = {task["id"]: task for task in list_job_tasks(
                store, profile_id, job_id, connection=connection, authorize=authorize)}
        except _JOB_READ_ERRORS:
            if unreadable is None:
                raise
            failed.add(job_id)
    queued = {}
    acknowledged = set()
    for row in rows:
        payload = row["payload"]
        if payload.get("profile_id") != profile_id:
            continue
        try:
            if row["action"] == "JOB_TASK_REMINDER_QUEUED":
                queued[payload["reminder_id"]] = payload
            else:
                acknowledged.add(payload["reminder_id"])
        except KeyError:
            if unreadable is None:
                raise
            failed.add(payload.get("job_id"))
    reminders = []
    for reminder_id, payload in queued.items():
        if reminder_id in acknowledged:
            continue
        try:
            job_id = payload["job_id"]
            task = tasks_by_job.get(job_id, {}).get(payload["task_id"])
            if (job_id in failed or task is None or task["status"] != "OPEN"
                    or task["reminder_generation"] != payload["sequence"]):
                continue
            reminders.append({**{key: payload[key] for key in (
                "reminder_id", "task_id", "profile_id", "job_id",
                "due_at", "reminder_at", "sequence")}, "title": task["title"],
                "application_id": task.get("application_id")})
        except KeyError:
            if unreadable is None:
                raise
            failed.add(payload.get("job_id"))
    return sorted((item for item in reminders if item["job_id"] not in failed),
                  key=lambda item: (item["reminder_at"], item["reminder_id"]))


def _reminder_rows(connection, profile_id: str) -> list:
    return list(connection.execute(select(m.audit).where(
        m.audit.c.action.in_(("JOB_TASK_REMINDER_QUEUED",
                              "JOB_TASK_REMINDER_ACKNOWLEDGED")),
        m.audit.c.payload["profile_id"].as_string() == profile_id,
    )).mappings())


def acknowledge_job_task_reminder(store, profile_id: str, reminder_id: str,
                                  request_id: str, *, connection=None,
                                  job_id: str | None = None, authorize=None) -> None:
    if not isinstance(reminder_id, str) or not reminder_id:
        raise ValueError("Reminder identifier is required")
    if connection is None:
        store.profile(profile_id)
    event_id = identity("job-task-reminder-ack", profile_id, reminder_id)
    entity = identity("job-task-reminders", profile_id)
    values = {"profile_id": profile_id, "reminder_id": reminder_id,
              "request_id": request_id}
    def append(owned_connection):
        if authorize is not None and job_id is None:
            raise PermissionError("Job task authority is unavailable")
        if job_id is not None:
            _authorize_job(owned_connection, profile_id, job_id, authorize)
        existing = owned_connection.execute(select(m.audit).where(
            m.audit.c.id == event_id)).mappings().one_or_none()
        if existing is not None:
            if (existing["entity_id"] != entity
                    or existing["action"] != "JOB_TASK_REMINDER_ACKNOWLEDGED"
                    or existing["payload"].get("reminder_id") != reminder_id):
                raise ValueError("Reminder acknowledgement conflicts with stored history")
            return
        upsert(owned_connection, m.audit, {
            "id": event_id, "entity_id": entity,
            "action": "JOB_TASK_REMINDER_ACKNOWLEDGED",
            "payload": {**values, "sequence": 1}, "timestamp": now(),
        })
    if connection is not None:
        append(connection)
        return
    with store.engine.begin() as owned_connection:
        if owned_connection.dialect.name == "sqlite":
            owned_connection.exec_driver_sql("BEGIN IMMEDIATE")
        append(owned_connection)


def _append_reminder_event(store, profile_id: str, reminder: dict, action: str) -> None:
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        _append_reminder_event_connection(connection, profile_id, reminder, action)


def _append_reminder_event_connection(connection, profile_id: str, reminder: dict,
                                      action: str, authorize=None) -> None:
    _authorize_job(connection, profile_id, reminder["job_id"], authorize)
    event_id = identity("job-task-reminder-queued", profile_id, reminder["reminder_id"])
    entity = _task_entity(profile_id, reminder["job_id"])
    existing = connection.execute(select(m.audit).where(
        m.audit.c.id == event_id)).mappings().one_or_none()
    expected = {key: reminder[key] for key in (
        "reminder_id", "task_id", "profile_id", "job_id",
        "due_at", "reminder_at", "sequence")}
    if existing is not None:
        if (existing["entity_id"] != entity or existing["action"] != action
                or any(existing["payload"].get(key) != value
                       for key, value in expected.items())):
            raise ValueError("Reminder identity conflicts with stored history")
        return
    upsert(connection, m.audit, {
        "id": event_id, "entity_id": entity, "action": action,
        "payload": {**expected, "title": reminder["title"],
                    "application_id": reminder.get("application_id"),
                    "sequence": reminder["sequence"]},
        "timestamp": now(),
    })
