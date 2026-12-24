"""Quiet-hours admission for scheduled browser source collection.

Set ``MJOBS_BROWSER_COLLECTION_QUIET_HOURS`` to a JSON object matching the
notification ``QuietHoursPolicy`` shape, for example
``{"enabled":true,"time_zone":"America/Chicago","start_local":"22:00","end_local":"07:00"}``.
The setting is opt-in: unset means disabled; ``{"enabled":false}`` explicitly
disables it. Malformed values fail closed only for scheduled browser discovery
operations and are never copied into logs, operation rows, or errors.

``MJOBS_DOCUMENT_WORKER_QUIET_HOURS``, ``MJOBS_APPLICATION_BROWSER_QUIET_HOURS``
and ``MJOBS_HIGH_CPU_QUIET_HOURS`` use the same shape but treat an explicitly
empty value as disabled. The high-CPU policy defers its declared worker kinds,
including every ``AI_EVALUATE_QUEUED`` operation regardless of whether the
configured provider runs locally or remotely; the document policy remains an
independent, narrower deferral.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import os

from sqlalchemy import and_, false, func, select

from packages.persistence import models as m
from services.notifications.quiet_hours import QuietHoursPolicy


CONFIG_ENV = "MJOBS_BROWSER_COLLECTION_QUIET_HOURS"
DOCUMENT_CONFIG_ENV = "MJOBS_DOCUMENT_WORKER_QUIET_HOURS"
APPLICATION_BROWSER_CONFIG_ENV = "MJOBS_APPLICATION_BROWSER_QUIET_HOURS"
HIGH_CPU_CONFIG_ENV = "MJOBS_HIGH_CPU_QUIET_HOURS"
MAX_CONFIG_BYTES = 1024
SCHEDULE_MARKERS = frozenset({"source-policy-v1", "saved-search-v1"})
DOCUMENT_WORKER_KINDS = frozenset({
    "PREPARE",
    "RESUME_EXTRACT_QUEUED",
    "UPLOADED_RESUME_COMPARE_QUEUED",
})
APPLICATION_BROWSER_KINDS = frozenset({
    "APPLICATION_DRY_RUN",
    "APPLY_MOCK",
})
# Declared high-CPU worker kinds: document rendering, extraction and comparison
# plus every durable AI evaluation. AI_EVALUATE_QUEUED is included whether its
# configured provider runs locally or remotely. Browser-backed work has its own
# policies, and HTTP-only, manual or interactive kinds are never in this class.
HIGH_CPU_KINDS = frozenset({
    "PREPARE",
    "RESUME_EXTRACT_QUEUED",
    "UPLOADED_RESUME_COMPARE_QUEUED",
    "AI_EVALUATE_QUEUED",
})
BROWSER_DIAGNOSTIC_KIND = "BROWSER_COLLECTION_DIAGNOSTIC"


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("BROWSER_QUIET_HOURS_CONFIG_INVALID")
        result[key] = value
    return result


def _utc_now():
    return datetime.now(timezone.utc)


def _instant(value):
    if value is None:
        return _utc_now()
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None):
        raise ValueError("BROWSER_QUIET_HOURS_CLOCK_INVALID")
    return value


def _load_policy(env_name, invalid_error, environ=None, *, allow_empty=False):
    """Read one bounded opt-in setting without exposing its value."""
    environment = os.environ if environ is None else environ
    raw = environment.get(env_name)
    if raw is None or (allow_empty and raw == ""):
        return QuietHoursPolicy()
    try:
        if (not isinstance(raw, str) or len(raw.encode("utf-8")) > MAX_CONFIG_BYTES):
            raise ValueError
        value = json.loads(raw, object_pairs_hook=_unique_object)
        return QuietHoursPolicy.from_mapping(value)
    except (UnicodeError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError(invalid_error) from None


def _is_policy_quiet(env_name, invalid_error, *, at=None, environ=None, allow_empty=False):
    try:
        policy = _load_policy(
            env_name, invalid_error, environ=environ, allow_empty=allow_empty,
        )
        return policy.is_quiet(_instant(at))
    except (TypeError, ValueError, OverflowError):
        return True


def quiet_hours_policy(environ=None):
    """Read the single bounded opt-in setting without exposing its value."""
    return _load_policy(CONFIG_ENV, "BROWSER_QUIET_HOURS_CONFIG_INVALID", environ=environ)


def is_quiet(at=None, environ=None):
    """Return true in the configured window; malformed opt-in fails closed."""
    return _is_policy_quiet(CONFIG_ENV, "BROWSER_QUIET_HOURS_CONFIG_INVALID", at=at, environ=environ)


def is_document_quiet(at=None, environ=None):
    """Return true in the configured document window; empty disables, malformed fails closed."""
    return _is_policy_quiet(
        DOCUMENT_CONFIG_ENV,
        "DOCUMENT_QUIET_HOURS_CONFIG_INVALID",
        at=at,
        environ=environ,
        allow_empty=True,
    )


def document_worker_clause():
    """SQL predicate matching only durable document-worker kinds."""
    return m.operations.c.kind.in_(tuple(sorted(DOCUMENT_WORKER_KINDS)))


def should_defer_document_worker(operation, *, at=None, environ=None):
    """Return true when a durable document operation is inside document quiet hours."""
    return (isinstance(operation, Mapping)
            and operation.get("kind") in DOCUMENT_WORKER_KINDS
            and is_document_quiet(at=at, environ=environ))


def is_application_browser_quiet(at=None, environ=None):
    """Return true in the configured application-browser window; empty disables, malformed fails closed."""
    return _is_policy_quiet(
        APPLICATION_BROWSER_CONFIG_ENV,
        "APPLICATION_BROWSER_QUIET_HOURS_CONFIG_INVALID",
        at=at,
        environ=environ,
        allow_empty=True,
    )


def application_browser_clause():
    """SQL predicate matching only queued application-browser kinds."""
    return m.operations.c.kind.in_(tuple(sorted(APPLICATION_BROWSER_KINDS)))


def should_defer_application_browser(operation, *, at=None, environ=None):
    """Return true when a durable application-browser operation is inside its quiet window."""
    return (isinstance(operation, Mapping)
            and operation.get("kind") in APPLICATION_BROWSER_KINDS
            and is_application_browser_quiet(at=at, environ=environ))


def is_high_cpu_quiet(at=None, environ=None):
    """Return true in the configured high-CPU window; empty disables, malformed fails closed."""
    return _is_policy_quiet(
        HIGH_CPU_CONFIG_ENV,
        "HIGH_CPU_QUIET_HOURS_CONFIG_INVALID",
        at=at,
        environ=environ,
        allow_empty=True,
    )


def high_cpu_clause():
    """SQL predicate matching only the declared compute-bound worker kinds."""
    return m.operations.c.kind.in_(tuple(sorted(HIGH_CPU_KINDS)))


def should_defer_high_cpu(operation, *, at=None, environ=None):
    """Return true when a durable compute-bound operation is inside high-CPU quiet hours."""
    return (isinstance(operation, Mapping)
            and operation.get("kind") in HIGH_CPU_KINDS
            and is_high_cpu_quiet(at=at, environ=environ))


def is_scheduled_browser_discovery(operation):
    """Match only durable scheduler operations for the exact DISCOVER kind."""
    if not isinstance(operation, Mapping) or operation.get("kind") != "DISCOVER":
        return False
    params = operation.get("params")
    return (isinstance(params, Mapping)
            and type(params.get("source_id")) is str and bool(params["source_id"])
            and type(params.get("scheduler")) is str
            and params["scheduler"] in SCHEDULE_MARKERS)


def scheduled_browser_discovery_clause():
    """SQL predicate using the currently persisted provider/source binding."""
    source_id = m.operations.c.params["source_id"].as_string()
    scheduler_match = m.operations.c.params["scheduler"].as_string().in_(
        tuple(sorted(SCHEDULE_MARKERS)),
    )
    browser_source = select(m.job_sources.c.id).where(
        m.job_sources.c.id == source_id,
        m.job_sources.c.provider.in_(("browser", "accessibility")),
        m.job_sources.c.strategy.in_(("BROWSER", "ACCESSIBILITY")),
    ).exists()
    return and_(
        m.operations.c.kind == "DISCOVER",
        # JSON paths that are absent or explicitly null yield SQL UNKNOWN.
        # Force the positive predicate to two-valued logic so NOT(predicate)
        # still keeps marker-free manual discovery rows dispatchable.
        func.coalesce(scheduler_match, false()),
        source_id.is_not(None),
        browser_source,
    )


def browser_diagnostic_clause():
    """Match only durable, queued browser collection diagnostic reruns."""
    return m.operations.c.kind == BROWSER_DIAGNOSTIC_KIND


def should_defer_browser_discovery(connection, operation, *, at=None, environ=None):
    """Check exact source ownership in the caller's current DB snapshot."""
    if (not is_scheduled_browser_discovery(operation)
            or not is_quiet(at=at, environ=environ)):
        return False
    source_id = operation["params"]["source_id"]
    source = connection.execute(select(m.job_sources.c.provider, m.job_sources.c.strategy).where(
        m.job_sources.c.id == source_id,
    )).mappings().one_or_none()
    return (source is not None and source["provider"] in ("browser", "accessibility")
            and source["strategy"] in ("BROWSER", "ACCESSIBILITY"))


def should_defer_browser_diagnostic(operation, *, at=None, environ=None):
    """Defer queued BrowserCollection diagnostic children during browser quiet hours."""
    return (isinstance(operation, Mapping)
            and operation.get("kind") == BROWSER_DIAGNOSTIC_KIND
            and is_quiet(at=at, environ=environ))
