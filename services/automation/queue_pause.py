"""MJ-REQ-153 durable per-queue pause gates backed by profile automation switches."""
from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from services.automation.global_switches import (
    GlobalAutomationSwitchDisabled, require_global_switch,
)


class QueuePaused(Exception):
    """A queued operation reached a durable per-queue pause boundary."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


QUEUE_PAUSE_CODES = frozenset({
    "AUTOMATION_AI_PROCESSING_DISABLED",
    "AUTOMATION_APPLICATION_PREP_DISABLED",
    "AUTOMATION_DOCUMENT_GENERATION_DISABLED",
})

_QUEUE_SWITCHES = {
    "AI_EVALUATE_QUEUED": ("ai_processing_enabled",),
    "PREPARE": ("application_prep_enabled", "document_generation_enabled"),
}
QUEUE_PAUSE_KINDS = frozenset(_QUEUE_SWITCHES)
RESUME_COLLECTION_CHECKPOINT = "resume_collection_checkpoint"
RESUME_PREPARE_CHECKPOINT = "resume_prepare_checkpoint"
INTERNAL_RESUME_CHECKPOINTS = frozenset({
    RESUME_COLLECTION_CHECKPOINT, RESUME_PREPARE_CHECKPOINT,
})


def _profile_id(kind, entity_id, params):
    if isinstance(entity_id, str) and entity_id:
        return entity_id
    if isinstance(params, dict):
        profile_id = params.get("profile_id")
        if isinstance(profile_id, str) and profile_id:
            return profile_id
    return None


def queue_pause_reason_for_profile(profile, kind):
    """Return the first disabled switch code for a queue kind, or None."""
    switches = _QUEUE_SWITCHES.get(kind)
    if switches is None or not isinstance(profile, dict):
        return None
    for switch_name in switches:
        try:
            require_global_switch(profile, switch_name)
        except GlobalAutomationSwitchDisabled as error:
            return error.code
    return None


def queue_pause_reason(store, connection, kind, entity_id, params):
    """Resolve the profile switch state for one queued preparation or AI operation."""
    if kind not in _QUEUE_SWITCHES:
        return None
    profile_id = _profile_id(kind, entity_id, params)
    if profile_id is None:
        return None
    try:
        profile = store.profile(profile_id, connection=connection)
    except NoResultFound:
        return None
    return queue_pause_reason_for_profile(profile, kind)


def _stored_profile_preferences(connection, profile_id):
    contact = connection.execute(select(m.profile_versions.c.contact).join(
        m.profiles, m.profiles.c.id == m.profile_versions.c.profile_id,
    ).where(
        m.profiles.c.id == profile_id,
        m.profile_versions.c.version == m.profiles.c.version,
    )).scalar_one_or_none()
    if not isinstance(contact, dict):
        return None
    preferences = contact.get("preferences")
    return preferences if isinstance(preferences, dict) else {}


def filter_paused_queue_rows(connection, rows):
    """Drop queued rows whose preparation/AI queue is currently paused."""
    if not rows:
        return rows
    cache = {}
    result = []
    for row in rows:
        kind = row["kind"]
        if kind not in _QUEUE_SWITCHES:
            result.append(row)
            continue
        profile_id = _profile_id(kind, row["entity_id"], row["params"])
        if profile_id is None:
            result.append(row)
            continue
        if profile_id not in cache:
            preferences = _stored_profile_preferences(connection, profile_id)
            cache[profile_id] = (
                {"preferences": preferences} if preferences is not None else None
            )
        profile = cache[profile_id]
        if (profile is not None
                and queue_pause_reason_for_profile(profile, kind) is not None):
            continue
        result.append(row)
    return result
