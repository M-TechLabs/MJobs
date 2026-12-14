"""Durable, revisioned application automation-mode selections.

Selections are stored as typed change rows, not in application trace or a run
request. This module records user choice only; it does not authorize execution.
"""
from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.configuration import configured_submission_policy


MODES = ("MANUAL", "ASSISTED", "REVIEW_BEFORE_SUBMIT", "AUTO_SUBMIT")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


class ApplicationAutomationModeError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _options(external_enabled: bool) -> list[dict[str, object]]:
    return [
        {"mode": mode, "available": True}
        for mode in MODES if mode != "AUTO_SUBMIT"
    ] + [{
        "mode": "AUTO_SUBMIT",
        "available": external_enabled,
        **({} if external_enabled else {"reason": "EXTERNAL_SUBMISSION_DISABLED"}),
    }]


def _scope(connection, profile_id: str, application_id: str):
    query = select(m.applications.c.id).where(
        m.applications.c.id == application_id,
        m.applications.c.profile_id == profile_id,
    )
    row = connection.execute(query).first()
    if row is None:
        raise NoResultFound("APPLICATION_NOT_FOUND")


def _latest(connection, profile_id: str, application_id: str):
    return connection.execute(select(m.application_automation_mode_changes).where(
        m.application_automation_mode_changes.c.profile_id == profile_id,
        m.application_automation_mode_changes.c.application_id == application_id,
    ).order_by(m.application_automation_mode_changes.c.revision.desc()).limit(1)
    ).mappings().one_or_none()


def _projection(profile_id: str, application_id: str, current, external_enabled: bool,
                *, replayed: bool | None = None) -> dict:
    result = {
        "profile_id": profile_id,
        "application_id": application_id,
        "mode": None if current is None else current["mode"],
        "revision": 0 if current is None else current["revision"],
        "available_modes": _options(external_enabled),
        "external_submission_enabled": external_enabled,
    }
    if replayed is not None:
        result["replayed"] = replayed
    return result


def read_application_automation_mode(store, profile_id: str, application_id: str) -> dict:
    """Read this profile's current explicit selection; no selection is neutral."""
    external_enabled = configured_submission_policy().external_submissions_enabled
    with store.engine.connect() as connection:
        _scope(connection, profile_id, application_id)
        current = _latest(connection, profile_id, application_id)
    return _projection(profile_id, application_id, current, external_enabled)


def set_application_automation_mode(store, profile_id: str, application_id: str, *,
                                    mode: str, expected_revision: int,
                                    request_id: str) -> dict:
    """Record one selection with application-scoped locking and CAS semantics."""
    if mode not in MODES:
        raise ApplicationAutomationModeError("APPLICATION_AUTOMATION_MODE_INVALID")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ApplicationAutomationModeError("APPLICATION_AUTOMATION_MODE_REVISION_INVALID")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise ApplicationAutomationModeError("APPLICATION_AUTOMATION_MODE_REQUEST_INVALID")

    policy = configured_submission_policy()
    external_enabled = policy.external_submissions_enabled is True
    change_id = identity("application-automation-mode-v1", profile_id,
                         application_id, request_id)
    changes = m.application_automation_mode_changes
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(m.applications.c.id).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        ).with_for_update()).first()
        if application is None:
            raise NoResultFound("APPLICATION_NOT_FOUND")

        prior = connection.execute(select(changes).where(
            changes.c.profile_id == profile_id,
            changes.c.application_id == application_id,
            changes.c.request_id == request_id,
        )).mappings().one_or_none()
        if prior is not None:
            if (prior["mode"] != mode
                    or prior["expected_revision"] != expected_revision):
                raise ApplicationAutomationModeError(
                    "APPLICATION_AUTOMATION_MODE_REQUEST_ID_REUSED")
            return _projection(profile_id, application_id, prior, external_enabled,
                               replayed=True)

        if mode == "AUTO_SUBMIT" and not external_enabled:
            raise ApplicationAutomationModeError(
                "AUTO_SUBMIT_UNAVAILABLE_EXTERNAL_SUBMISSION_DISABLED")

        current = _latest(connection, profile_id, application_id)
        current_revision = 0 if current is None else current["revision"]
        if expected_revision != current_revision:
            raise ApplicationAutomationModeError(
                "APPLICATION_AUTOMATION_MODE_REVISION_CONFLICT")
        revision = current_revision + 1
        connection.execute(changes.insert().values(
            id=change_id,
            profile_id=profile_id,
            application_id=application_id,
            mode=mode,
            expected_revision=expected_revision,
            revision=revision,
            request_id=request_id,
            created_at=now(),
        ))
        created = {
            "mode": mode,
            "revision": revision,
        }
        return _projection(profile_id, application_id, created, external_enabled,
                           replayed=False)
