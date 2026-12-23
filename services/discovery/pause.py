"""MJ-REQ-153 pause gates for DISCOVER operations, shared by claim, worker and scheduler."""
from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from services.automation.global_switches import discovery_profile_enabled


DISCOVERY_PAUSE_CODES = frozenset({
    "AUTOMATION_DISCOVERY_DISABLED", "SEARCH_PROFILE_PAUSED", "SOURCE_PAUSED",
})


def discovery_pause_reason(store, connection, kind, entity_id, params):
    """Return a pause code while a DISCOVER operation's profile, search or source is paused."""
    if kind != "DISCOVER":
        return None
    params = params if isinstance(params, dict) else {}
    profile_ids = {entity_id}
    listed = params.get("profile_ids")
    if isinstance(listed, list):
        profile_ids.update(pid for pid in listed if isinstance(pid, str) and pid)
    for profile_id in sorted(pid for pid in profile_ids if isinstance(pid, str) and pid):
        try:
            profile = store.profile(profile_id, connection=connection)
        except NoResultFound:
            # Unknown profiles keep the existing worker validation outcome.
            continue
        if not discovery_profile_enabled(profile):
            return "AUTOMATION_DISCOVERY_DISABLED"
    search_profile_id = params.get("search_profile_id")
    if isinstance(search_profile_id, str) and search_profile_id:
        enabled = connection.execute(select(m.search_profiles.c.enabled).where(
            m.search_profiles.c.id == search_profile_id)).scalar_one_or_none()
        if enabled is not None and not enabled:
            return "SEARCH_PROFILE_PAUSED"
    source_id = params.get("source_id")
    if isinstance(source_id, str) and source_id:
        source_enabled = connection.execute(select(m.job_sources.c.enabled).where(
            m.job_sources.c.id == source_id)).scalar_one_or_none()
        if source_enabled is not None and not source_enabled:
            return "SOURCE_PAUSED"
    return None


def paused_queued_discovery(store, connection, row):
    """True for a queued DISCOVER row whose pause gate is currently closed."""
    return (row.get("state") == "QUEUED"
            and discovery_pause_reason(store, connection, row.get("kind"),
                                       row.get("entity_id"), row.get("params")) is not None)
