"""Local-only, profile-scoped read and reminder routes for job tasks."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import NoResultFound

from packages.persistence import models as m

from services.notifications.quiet_hours import QuietHoursPolicy
from services.tracking.job_tasks import (
    acknowledge_job_task_reminder,
    cancel_job_task,
    complete_job_task,
    create_job_task,
    edit_job_task,
    snooze_job_task,
    list_job_tasks,
    pending_job_task_reminders,
    queue_due_job_task_reminders,
)


class ReminderAcknowledgeInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def bounded_request_id(self):
        if self.request_id != self.request_id.strip():
            raise ValueError("Reminder request identifier cannot have surrounding whitespace")
        return self


class _TaskInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    request_id: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def bounded_request_id(self):
        if self.request_id != self.request_id.strip():
            raise ValueError("Task request identifier cannot have surrounding whitespace")
        return self


class TaskWriteInput(_TaskInput):
    title: str = Field(min_length=1, max_length=200)
    due_local: str = Field(min_length=1, max_length=32)
    timezone: str = Field(min_length=1, max_length=128)
    # Selects the earlier (0) or later (1) instant of a repeated local hour.
    fold: int | None = Field(default=None, ge=0, le=1)
    # Optional explicit link to an application owned by this profile and job.
    application_id: str | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def bounded_application_id(self):
        if (self.application_id is not None
                and self.application_id != self.application_id.strip()):
            raise ValueError("Application identifier cannot have surrounding whitespace")
        return self


class TaskSnoozeInput(_TaskInput):
    until_local: str = Field(min_length=1, max_length=32)
    timezone: str = Field(min_length=1, max_length=128)
    fold: int | None = Field(default=None, ge=0, le=1)


def _not_found():
    raise HTTPException(status_code=404, detail="Job task resource not found") from None


def _resolve_quiet_hours(resolver: Callable[[str], QuietHoursPolicy] | None,
                         profile_id: str) -> QuietHoursPolicy:
    if not callable(resolver):
        raise HTTPException(status_code=503,
                            detail="Task reminder scan is unavailable") from None
    try:
        configured = resolver(profile_id)
        if not isinstance(configured, QuietHoursPolicy):
            raise ValueError("Quiet-hours policy is unavailable")
        policy = QuietHoursPolicy.from_mapping({
            "enabled": configured.enabled,
            "time_zone": configured.time_zone,
            "start_local": configured.start_local,
            "end_local": configured.end_local,
        })
    except Exception:
        raise HTTPException(status_code=503,
                            detail="Task reminder scan is unavailable") from None
    return policy


def profile_job_authority(connection, profile_id: str, job_id: str | None) -> bool:
    """Allow a profile, and optionally a job that is a current match or owned application.

    Reads the profile row with a lock (a no-op on SQLite) so a concurrent profile
    change cannot make a stale match authorize a task write or reminder.
    """
    version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
    if version is None:
        return False
    if job_id is None:
        return True
    current_match = connection.execute(select(m.matches.c.id).where(
        m.matches.c.profile_id == profile_id, m.matches.c.job_id == job_id,
        m.matches.c.profile_version == version).limit(1)).first()
    if current_match is not None:
        return True
    return connection.execute(select(m.applications.c.id).where(
        m.applications.c.profile_id == profile_id,
        m.applications.c.job_id == job_id).limit(1)).first() is not None


def profile_job_application_authority(connection, profile_id: str, job_id: str,
                                      application_id: str) -> bool:
    """Allow an explicit application link only for an application owned by the profile on this job."""
    version = connection.execute(select(m.profiles.c.version).where(
        m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
    if version is None:
        return False
    return connection.execute(select(m.applications.c.id).where(
        m.applications.c.id == application_id,
        m.applications.c.profile_id == profile_id,
        m.applications.c.job_id == job_id).limit(1)).first() is not None


def _deny_application_authority(connection, profile_id: str, job_id: str,
                                application_id: str) -> bool:
    return False


def _with_job_labels(connection, profile_id: str, reminders: list[dict]) -> list[dict]:
    """Name each reminder's job and explicit application link so a profile-wide list is readable."""
    if not reminders:
        return []
    rows = connection.execute(select(
        m.jobs.c.id, m.jobs.c.title, m.companies.c.name,
    ).join(m.companies, m.companies.c.id == m.jobs.c.company_id).where(
        m.jobs.c.id.in_({item["job_id"] for item in reminders})))
    labels = {job_id: (title, company) for job_id, title, company in rows}
    application_ids = {item["application_id"] for item in reminders
                       if item.get("application_id") is not None}
    applications = {}
    if application_ids:
        application_rows = connection.execute(select(
            m.applications.c.id, m.applications.c.job_id,
            m.applications.c.state, m.applications.c.target,
        ).where(
            m.applications.c.profile_id == profile_id,
            m.applications.c.id.in_(application_ids),
            m.applications.c.job_id.in_({item["job_id"] for item in reminders}),
        ))
        applications = {(app_id, job_id): (state, target)
                        for app_id, job_id, state, target in application_rows}
    enriched = []
    for item in reminders:
        result = {**item, "job_title": labels.get(item["job_id"], (None, None))[0],
                  "company": labels.get(item["job_id"], (None, None))[1]}
        if item.get("application_id") is not None:
            state, target = applications.get(
                (item["application_id"], item["job_id"]), (None, None))
            result["application_state"] = state
            result["application_target"] = target
        enriched.append(result)
    return enriched


def _reminder_list(connection, profile_id: str, reminders: list[dict],
                   unreadable: set) -> list[dict]:
    """Readable reminders, then one warning row for each job that could not be read."""
    warnings = [{"unavailable": True, "reminder_id": f"unavailable:{job_id}",
                 "profile_id": profile_id, "job_id": job_id}
                for job_id in sorted(unreadable, key=str)]
    return _with_job_labels(connection, profile_id, reminders + warnings)


def create_job_tasks_router(
        store,
        quiet_hours_resolver: Callable[[str], QuietHoursPolicy] | None = None,
        job_authority: Callable[[object, str, str | None], bool] | None = None,
        application_authority: Callable[[object, str, str, str], bool] | None =
        profile_job_application_authority,
) -> APIRouter:
    """Build local-only routes.

    The authority callback receives the active connection, profile ID and optional job
    ID. It must lock/read current profile state and allow a job only for a current
    match or an application owned by that profile. An explicit application ID is
    additionally checked by ``application_authority``, which fails closed when absent.
    """
    router = APIRouter()
    effective_application_authority = (
        application_authority if callable(application_authority)
        else _deny_application_authority)

    def authorize(connection, profile_id: str, job_id: str | None,
                  application_id: str | None = None) -> None:
        if not callable(job_authority):
            raise HTTPException(status_code=503,
                                detail="Job task authority is unavailable") from None
        if job_authority(connection, profile_id, job_id) is not True:
            _not_found()
        if application_id is not None:
            if not callable(application_authority):
                raise HTTPException(status_code=503,
                                    detail="Job task authority is unavailable") from None
            if application_authority(
                    connection, profile_id, job_id, application_id) is not True:
                _not_found()

    def begin_immediate(connection) -> None:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")

    @router.get("/profiles/{profile_id}/jobs/{job_id}/tasks")
    def job_tasks_read(profile_id: str, job_id: str):
        try:
            with store.engine.begin() as connection:
                begin_immediate(connection)
                authorize(connection, profile_id, job_id)
                return list_job_tasks(store, profile_id, job_id,
                                      connection=connection, authorize=job_authority)
        except (NoResultFound, PermissionError, ValueError):
            _not_found()

    @router.get("/profiles/{profile_id}/task-reminders")
    def task_reminders_read(profile_id: str):
        try:
            with store.engine.begin() as connection:
                begin_immediate(connection)
                authorize(connection, profile_id, None)
                unreadable = set()
                reminders = pending_job_task_reminders(
                    store, profile_id, connection=connection, authorize=job_authority,
                    unreadable=unreadable)
                return _reminder_list(connection, profile_id, reminders, unreadable)
        except (NoResultFound, PermissionError, ValueError):
            _not_found()

    @router.post("/profiles/{profile_id}/task-reminders/scan")
    def task_reminders_scan(profile_id: str):
        policy = _resolve_quiet_hours(quiet_hours_resolver, profile_id)
        try:
            with store.engine.begin() as connection:
                begin_immediate(connection)
                authorize(connection, profile_id, None)
                unreadable = set()
                reminders = queue_due_job_task_reminders(
                    store, profile_id, quiet_hours=policy, connection=connection,
                    authorize=job_authority, unreadable=unreadable)
                return _reminder_list(connection, profile_id, reminders, unreadable)
        except (NoResultFound, PermissionError):
            _not_found()
        except ValueError:
            raise HTTPException(status_code=503,
                                detail="Task reminder scan is unavailable") from None

    @router.post("/profiles/{profile_id}/task-reminders/{reminder_id}/ack")
    def task_reminder_acknowledge(profile_id: str, reminder_id: str,
                                  value: ReminderAcknowledgeInput):
        try:
            with store.engine.begin() as connection:
                begin_immediate(connection)
                authorize(connection, profile_id, None)
                pending = pending_job_task_reminders(
                    store, profile_id, connection=connection,
                    authorize=job_authority, unreadable=set())
                reminder = next((item for item in pending
                                 if item["reminder_id"] == reminder_id), None)
                if reminder is None:
                    _not_found()
                acknowledge_job_task_reminder(
                    store, profile_id, reminder_id, value.request_id,
                    connection=connection, job_id=reminder["job_id"],
                    authorize=job_authority)
        except (NoResultFound, PermissionError):
            _not_found()
        except ValueError:
            raise HTTPException(status_code=409,
                                detail="Reminder could not be acknowledged") from None
        return {"acknowledged": True, "reminder_id": reminder_id}

    def write(profile_id: str, job_id: str, operation, application_id: str | None = None):
        """Authorize first (404 without side effects), then write under the same authority."""
        try:
            with store.engine.begin() as connection:
                begin_immediate(connection)
                authorize(connection, profile_id, job_id, application_id)
            return operation()
        except (NoResultFound, PermissionError, LookupError):
            _not_found()
        except ValueError:
            raise HTTPException(status_code=422,
                                detail="Task request is invalid") from None

    base = "/profiles/{profile_id}/jobs/{job_id}/tasks"

    @router.post(base)
    def job_task_create(profile_id: str, job_id: str, value: TaskWriteInput):
        return write(
            profile_id, job_id,
            lambda: create_job_task(
                store, profile_id, job_id, value.title, value.due_local, value.timezone,
                value.request_id, fold=value.fold, authorize=job_authority,
                application_id=value.application_id,
                authorize_application=effective_application_authority),
            value.application_id)

    @router.post(base + "/{task_id}/edit")
    def job_task_edit(profile_id: str, job_id: str, task_id: str, value: TaskWriteInput):
        def operation():
            options = {"title": value.title, "due_local": value.due_local,
                       "timezone_name": value.timezone, "fold": value.fold,
                       "authorize": job_authority,
                       "authorize_application": effective_application_authority}
            if "application_id" in value.model_fields_set:
                options["application_id"] = value.application_id
            return edit_job_task(store, profile_id, job_id, task_id,
                                 value.request_id, **options)
        explicit_application = (value.application_id
                                if "application_id" in value.model_fields_set else None)
        return write(profile_id, job_id, operation, explicit_application)

    @router.post(base + "/{task_id}/snooze")
    def job_task_snooze(profile_id: str, job_id: str, task_id: str, value: TaskSnoozeInput):
        return write(profile_id, job_id, lambda: snooze_job_task(
            store, profile_id, job_id, task_id, value.until_local, value.timezone,
            value.request_id, fold=value.fold, authorize=job_authority,
            authorize_application=effective_application_authority))

    @router.post(base + "/{task_id}/cancel")
    def job_task_cancel(profile_id: str, job_id: str, task_id: str, value: _TaskInput):
        return write(profile_id, job_id, lambda: cancel_job_task(
            store, profile_id, job_id, task_id, value.request_id,
            authorize=job_authority,
            authorize_application=effective_application_authority))

    @router.post(base + "/{task_id}/complete")
    def job_task_complete(profile_id: str, job_id: str, task_id: str, value: _TaskInput):
        return write(profile_id, job_id, lambda: complete_job_task(
            store, profile_id, job_id, task_id, value.request_id,
            authorize=job_authority,
            authorize_application=effective_application_authority))

    return router
