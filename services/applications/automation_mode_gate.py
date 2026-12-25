"""MJ-REQ-123: what a saved application automation mode permits a browser run to do.

The gate only ever removes permission. It never authorizes a run or a submission:
pause, review, consent and submission-policy gates still apply. An application
with no saved mode keeps the behavior of those gates alone.
"""
from __future__ import annotations

from sqlalchemy import select

from packages.persistence import models as m

MANUAL_BLOCKED = "APPLICATION_AUTOMATION_MODE_MANUAL"
ASSISTED_SUBMIT_BLOCKED = "APPLICATION_AUTOMATION_MODE_ASSISTED_NO_SUBMIT"


def automation_mode_blocker(connection, application_id: str, *, submit: bool) -> str | None:
    """Return why the latest saved mode refuses this run, or ``None``.

    MANUAL: the user applies themselves, so no run fills the form.
    ASSISTED: a run may fill and stop; the user performs the submission.
    REVIEW_BEFORE_SUBMIT and AUTO_SUBMIT add no restriction of their own.
    """
    changes = m.application_automation_mode_changes
    mode = connection.execute(
        select(changes.c.mode)
        .join(m.applications, (m.applications.c.id == changes.c.application_id)
              & (m.applications.c.profile_id == changes.c.profile_id))
        .where(changes.c.application_id == application_id)
        .order_by(changes.c.revision.desc())
        .limit(1)
    ).scalar_one_or_none()
    return automation_mode_value_blocker(mode, submit=submit)


def automation_mode_value_blocker(mode: str | None, *, submit: bool) -> str | None:
    """Apply policy to the mode read as part of a worker's control snapshot."""
    if mode == "MANUAL":
        return MANUAL_BLOCKED
    if mode == "ASSISTED" and submit is not False:
        return ASSISTED_SUBMIT_BLOCKED
    return None


def dry_run_retry_blocker(connection, operation, *, lock=True) -> str | None:
    """Refuse to requeue or offer a controlled fill that the saved mode forbids."""
    if lock:
        # A mode save locks the application row, so this serializes with it.
        connection.execute(select(m.applications.c.id).where(
            m.applications.c.id == operation["entity_id"]).with_for_update())
    return automation_mode_blocker(connection, operation["entity_id"], submit=False)
