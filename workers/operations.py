"""Bounded claims and safe recovery; application state owns submission truth."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import os
import sqlite3
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError

from services.discovery.pause import discovery_pause_reason, is_company_paused
from services.automation.queue_pause import (
    QUEUE_PAUSE_KINDS, filter_paused_queue_rows, queue_pause_reason,
    typed_route_profile_is_stale,
)
from packages.domain.operation_types import validate_operation_type
from packages.domain.operation_errors import (
    OPERATION_ERROR_CATEGORIES, operation_error_category,
)
from packages.persistence import models as m
from packages.persistence.bounds import DatabaseOperationTimeout
from packages.persistence.store import now, identity
from services.audit_history import record_application_preparation_event
from workers.operation_log_context import resolve_operation_log_context
from workers.structured_logging import log_operation_finished

QUEUES = {"DISCOVER": "mjobs-discovery", "COMPANY_DISCOVER": "mjobs-company-discovery",
          "BROWSER_COLLECTION_DIAGNOSTIC": "mjobs-discovery",
          "AI_EVALUATE_QUEUED": "mjobs-ai",
          "COMPANY_SOURCE_REFRESH": "mjobs-company-discovery", "PREPARE": "mjobs-document",
          "RESUME_EXTRACT_QUEUED": "mjobs-document", "UPLOADED_RESUME_COMPARE_QUEUED": "mjobs-document",
          "APPLY_MOCK": "mjobs-application", "APPLICATION_FORM_REVIEW": "mjobs-application",
          "APPLICATION_DRY_RUN": "mjobs-application"}
OPERATION_CATEGORIES = {
    "DISCOVER": "source_collection",
    "BROWSER_COLLECTION_DIAGNOSTIC": "source_collection",
    "COMPANY_DISCOVER": "company_discovery",
    "COMPANY_SOURCE_REFRESH": "company_discovery",
    "AI_EVALUATE": "ai",
    "AI_EVALUATE_QUEUED": "ai",
    "RESUME_EXTRACT": "document_generation",
    "RESUME_EXTRACT_QUEUED": "document_generation",
    "UPLOADED_RESUME_COMPARE": "document_generation",
    "UPLOADED_RESUME_COMPARE_QUEUED": "document_generation",
    "PREPARE": "document_generation",
    "APPLY_MOCK": "application_automation",
    "APPLICATION_FORM_REVIEW": "application_automation",
    "APPLICATION_DRY_RUN": "application_automation",
    "MANUAL_AUTH": "application_automation",
}
CATEGORY_LIMITS = {
    "source_collection": (2, 4),
    "company_discovery": (1, 2),
    "ai": (1, 2),
    "document_generation": (1, 2),
    "application_automation": (1, 2),
}
CATEGORY_KINDS = {
    category: tuple(kind for kind, operation_category in OPERATION_CATEGORIES.items()
                    if operation_category == category)
    for category in CATEGORY_LIMITS
}
CATEGORIES = tuple(CATEGORY_LIMITS)
MAX_ATTEMPTS = 3
INLINE_KINDS = ("AI_EVALUATE", "RESUME_EXTRACT", "UPLOADED_RESUME_COMPARE", "MANUAL_AUTH")
NON_RETRYABLE_KINDS = frozenset({"BROWSER_COLLECTION_DIAGNOSTIC"})


def _saved_error_category(row):
    """Retain a previously saved canonical failure category for Activity readback."""
    metadata = row["recovery_metadata"] if row is not None else None
    if isinstance(metadata, dict):
        category = metadata.get("error_category")
        if type(category) is str and category in OPERATION_ERROR_CATEGORIES:
            return category
    return operation_error_category(row["error"] if row is not None else None)


class _CancellationCommit:
    """One transaction's outcome; another attempt cannot resolve this event."""

    def __init__(self):
        self.resolved = threading.Event()
        self.committed = False

    def resolve(self, committed):
        self.committed = committed
        self.resolved.set()


class _LocalCancellation:
    """Pause local polling while the current cancellation transaction resolves."""

    def __init__(self):
        self._lock = threading.Lock()
        self._attempt = None

    def stage(self):
        attempt = _CancellationCommit()
        with self._lock:
            self._attempt = attempt
        return attempt

    def wait_for_commit(self, timeout=1):
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                attempt = self._attempt
            if attempt is None:
                return False
            if not attempt.resolved.wait(max(0, deadline - time.monotonic())):
                return False
            if attempt.committed:
                return True
            with self._lock:
                if self._attempt is attempt:
                    return False
            # A failed attempt may already have a successor. Observe that
            # transaction without restarting this call's finite wait budget.
            if time.monotonic() >= deadline:
                return False

    def pending(self):
        """Return whether the latest staged cancellation attempt is unresolved."""
        with self._lock:
            attempt = self._attempt
        return attempt is not None and not attempt.resolved.is_set()


_LOCAL_CANCELLATIONS: dict[str, _LocalCancellation] = {}
_LOCAL_CANCELLATIONS_LOCK = threading.Lock()


class OperationCancelled(Exception):
    """Cooperative stop before an irreversible submission reservation."""


class OperationTimedOut(TimeoutError):
    """The worker operation exceeded its configured monotonic time budget."""


class OperationControlUnavailable(RuntimeError):
    """Durable authorization could not be read; this is not user cancellation."""

    def __init__(self):
        super().__init__("OPERATION_CONTROL_UNAVAILABLE")


class OperationConcurrencyLimit(Exception):
    """The configured category concurrency ceiling is currently occupied."""


class OperationActionError(ValueError):
    """A manual operation action is not valid for the persisted state."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def fence_saved_search_admission(connection, kind, profile_id, params):
    """Fence every saved-search admission before acquiring an operation-row lock."""
    if kind != "DISCOVER" or not isinstance(params, dict) or not params.get("search_profile_id"):
        return
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    connection.execute(select(m.profiles.c.id).where(
        m.profiles.c.id == profile_id).with_for_update()).first()
    deleted = connection.execute(select(m.audit.c.id).where(
        m.audit.c.entity_id == params["search_profile_id"],
        m.audit.c.action == "SEARCH_PROFILE_DELETION_REQUESTED").limit(1)).first()
    if deleted:
        raise OperationActionError("SAVED_SEARCH_DELETED")


def register_operation_cancellation(operation_id):
    """Expose one process-local wakeup while durable state remains authoritative."""
    cancellation = _LocalCancellation()
    with _LOCAL_CANCELLATIONS_LOCK:
        _LOCAL_CANCELLATIONS[operation_id] = cancellation
    return cancellation


def unregister_operation_cancellation(operation_id, cancellation):
    with _LOCAL_CANCELLATIONS_LOCK:
        if _LOCAL_CANCELLATIONS.get(operation_id) is cancellation:
            del _LOCAL_CANCELLATIONS[operation_id]


def _stage_operation_cancellation(operation_id):
    with _LOCAL_CANCELLATIONS_LOCK:
        cancellation = _LOCAL_CANCELLATIONS.get(operation_id)
    return cancellation.stage() if cancellation is not None else None


def timeout():
    seconds = int(os.environ.get("MJOBS_OPERATION_TIMEOUT", "180"))
    if not 30 <= seconds <= 600:
        raise ValueError("Operation timeout must be 30 through 600 seconds")
    return seconds


def category_limit(category):
    if category not in CATEGORY_LIMITS:
        raise ValueError("Unsupported operation concurrency category")
    default, maximum = CATEGORY_LIMITS[category]
    try:
        count = int(os.environ.get("MJOBS_" + category.upper() + "_CONCURRENCY", str(default)))
    except (TypeError, ValueError) as error:
        raise ValueError("Operation concurrency outside conservative bounds") from error
    if not 1 <= count <= maximum:
        raise ValueError("Operation concurrency outside conservative bounds")
    return count


def limit(kind):
    try:
        category = OPERATION_CATEGORIES[kind]
    except KeyError as error:
        raise ValueError("Unsupported operation kind") from error
    return category_limit(category)


def _lock(connection, category):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                           {"key": 649106700 + CATEGORIES.index(category)})


def _expire_inline(connection, timestamp):
    # Inline work is never replayed after the owning API process exits.
    connection.execute(update(m.operations).where(
        m.operations.c.kind.in_(tuple(kind for kind in INLINE_KINDS if kind != "MANUAL_AUTH")),
        m.operations.c.state == "RUNNING",
        m.operations.c.lease_expires_at <= timestamp,
    ).values(state="FAILED", error="LEASE_EXPIRED", lease_expires_at=None,
             updated_at=timestamp, completed_at=timestamp, current_step="FINALIZING"))
    # A missed lease is not proof that a headed browser has exited. Retain
    # its capacity until the owning call confirms closure; never replay it.
    connection.execute(update(m.operations).where(
        m.operations.c.kind == "MANUAL_AUTH", m.operations.c.state == "RUNNING",
        m.operations.c.lease_expires_at <= timestamp,
    ).values(state="BLOCKED", error="BROWSER_RELEASE_UNCONFIRMED",
             updated_at=timestamp, current_step="FINALIZING"))


def _browser_capacity_held():
    return ((m.operations.c.state == "RUNNING") |
            ((m.operations.c.kind == "MANUAL_AUTH") &
             (m.operations.c.state == "BLOCKED") &
             (m.operations.c.error == "BROWSER_RELEASE_UNCONFIRMED")))


def _application_browser_busy(connection, category, kind, entity_id):
    if category != "application_automation":
        return False
    if kind == "MANUAL_AUTH" and connection.execute(select(m.attempts.c.id).where(
            m.attempts.c.application_id == entity_id,
            m.attempts.c.state == "RUNNING").limit(1)).first() is not None:
        # Physical attempts reserve the same browser before opening Chromium.
        # Their age or an expired worker lease cannot prove browser closure.
        return True
    # A saved browser profile cannot be opened by a worker and a manual
    # window simultaneously, even when the global ceiling is greater than one.
    return bool(connection.execute(select(func.count()).select_from(m.operations).where(
        m.operations.c.kind.in_(CATEGORY_KINDS[category]),
        _browser_capacity_held(),
        m.operations.c.entity_id == entity_id,
        (m.operations.c.kind == "MANUAL_AUTH") if kind != "MANUAL_AUTH" else True,
    )).scalar_one())


def is_inert_lever_operation(connection, row):
    """Reserve staged Lever intents for their dedicated non-executable lifecycle."""
    if row["kind"] != "COMPANY_DISCOVER":
        return False
    params = row["params"]
    if isinstance(params, dict) and "lever_bootstrap" in params:
        return True
    # Even a missing or changed marker must not admit a ledger-bound operation.
    return connection.execute(select(m.lever_bootstrap_pending_intents.c.id).where(
        m.lever_bootstrap_pending_intents.c.operation_id == row["id"],
    ).limit(1)).first() is not None


def claim(store, operation_id, *, _return_diagnostic_refusal=False):
    with store.engine.begin() as connection:
        initial = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one()
        if terminalize_invalid_operation_type(
                store, connection, initial, OPERATION_CATEGORIES):
            return None
        kind = initial["kind"]
        category = OPERATION_CATEGORIES[kind]
        _lock(connection, category)
        _expire_inline(connection, now())
        row = connection.execute(select(m.operations).where(m.operations.c.id == operation_id).with_for_update()).mappings().one()
        if (row["state"] != "QUEUED" or row["cancel_requested"]
                or (row["next_attempt_at"] and row["next_attempt_at"] > now())):
            return None
        if kind in NON_RETRYABLE_KINDS and (row["attempt_count"] != 0 or row["retry_count"] != 0):
            return None
        if kind in {"DISCOVER", "COMPANY_DISCOVER", "COMPANY_SOURCE_REFRESH"} and discovery_pause_reason(
                store, connection, kind, row["entity_id"], row["params"]) is not None:
            # A paused saved search, source, company or profile stays queued without an attempt.
            return None
        if kind in {"APPLY_MOCK", "APPLICATION_DRY_RUN", "APPLICATION_FORM_REVIEW"}:
            app_company_id = connection.execute(
                select(m.jobs.c.company_id)
                .join(m.applications, m.applications.c.job_id == m.jobs.c.id)
                .where(m.applications.c.id == row["entity_id"])
            ).scalar_one_or_none()
            if app_company_id is not None and is_company_paused(connection, app_company_id):
                return None
        if (kind in QUEUE_PAUSE_KINDS
                and not typed_route_profile_is_stale(store, row)
                and queue_pause_reason(
                    store, connection, kind, row["entity_id"], row["params"],
                    operation_id=row["id"]) is not None):
            # A paused preparation or AI queue stays queued without an attempt.
            return None
        from workers.browser_quiet_hours import should_defer_browser_diagnostic
        if should_defer_browser_diagnostic(row):
            # A diagnostic delivered before quiet hours began stays queued;
            # its parent/source authorization is revalidated on the next claim.
            return None
        if kind == "BROWSER_COLLECTION_DIAGNOSTIC":
            from services.discovery.browser_diagnostic import validate_diagnostic_child_claim
            refusal_code = validate_diagnostic_child_claim(connection, row)
            if refusal_code is not None:
                timestamp = now()
                connection.execute(update(m.operations).where(
                    m.operations.c.id == operation_id,
                    m.operations.c.state == "QUEUED",
                ).values(
                    state="BLOCKED",
                    error=refusal_code,
                    lease_expires_at=None,
                    next_attempt_at=None,
                    updated_at=timestamp,
                    completed_at=timestamp,
                    current_step="FINALIZING",
                    recovery_metadata={"action": "MANUAL_REVIEW"},
                ))
                store._audit(connection, operation_id, "BROWSER_COLLECTION_DIAGNOSTIC_REFUSED", {
                    "schema_version": 1,
                    "diagnostic_operation_id": operation_id,
                    "reason": refusal_code,
                    "stage": "CLAIM",
                })
                if _return_diagnostic_refusal:
                    return {"_claim_refused": True, "id": operation_id, "error": refusal_code}
                return None
        from workers.browser_quiet_hours import (
            should_defer_application_browser,
            should_defer_browser_discovery,
            should_defer_document_worker,
            should_defer_high_cpu,
        )
        if (should_defer_browser_discovery(connection, row)
                or should_defer_document_worker(row)
                or should_defer_application_browser(row)
                or should_defer_high_cpu(row)):
            # A task may already have reached RQ before quiet hours began.
            # Keep its durable operation queued for the outbox to redispatch;
            # consume no attempt, lease, due timestamp, or cancellation state.
            return None
        if is_inert_lever_operation(connection, row):
            # The dedicated staged lifecycle does not authorize execution.
            return None
        active = connection.execute(select(func.count()).select_from(m.operations).where(
            m.operations.c.kind.in_(CATEGORY_KINDS[category]), _browser_capacity_held())).scalar_one()
        if active >= limit(kind) or _application_browser_busy(connection, category, kind, row["entity_id"]):
            return None
        timestamp = now()
        if (kind == "COMPANY_DISCOVER" and isinstance(row["params"], dict)
                and row["params"].get("dispatch_priority") != "HIGH"):
            # A normal delivery may already be ahead in RQ when another request
            # gains priority. Defer without consuming an attempt; the outbox can
            # redeliver it after high-priority discovery has been claimed.
            pending_high = connection.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "COMPANY_DISCOVER",
                m.operations.c.state == "QUEUED",
                m.operations.c.cancel_requested.is_(False),
                m.operations.c.params["dispatch_priority"].as_string() == "HIGH",
                or_(m.operations.c.next_attempt_at.is_(None),
                    m.operations.c.next_attempt_at <= timestamp),
            ).limit(1)).scalar_one_or_none()
            if pending_high is not None:
                return None
        if kind == "PREPARE":
            from services.matching.preparation_priority import scheduling_key
            candidates = connection.execute(select(m.operations).where(
                m.operations.c.kind == "PREPARE", m.operations.c.state == "QUEUED",
                m.operations.c.cancel_requested.is_(False),
                or_(m.operations.c.next_attempt_at.is_(None), m.operations.c.next_attempt_at <= timestamp),
            )).mappings().all()
            candidates = filter_paused_queue_rows(connection, candidates)
            if not candidates:
                return None
            # A stale FIFO delivery does not consume an attempt. The outbox
            # redispatches it after the RQ delivery finishes, preserving its ID.
            if min(candidates, key=lambda candidate: scheduling_key(candidate, timestamp))["id"] != operation_id:
                return None
        values = {"state": "RUNNING", "attempt_count": row["attempt_count"] + 1,
                  "last_attempt_at": timestamp, "updated_at": timestamp,
                  "current_step": "PREPARING", "progress": max(1, row["progress"] or 0),
                  "started_at": row["started_at"] or timestamp, "completed_at": None,
                  "next_attempt_at": None,
                  "lease_expires_at": (datetime.now(timezone.utc) + timedelta(seconds=timeout() + 30)).isoformat()}
        connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(**values))
        store._audit(connection, operation_id, "OPERATION_ATTEMPT_STARTED",
                     {"attempt_count": values["attempt_count"]})
        if kind == "PREPARE" and isinstance(row["params"].get("job_id"), str):
            record_application_preparation_event(
                connection, "APPLICATION_STARTED", row["entity_id"],
                row["params"]["job_id"], operation_id, values["attempt_count"])
        return {**dict(row), **values}


def admit_inline(store, kind, entity_id, *, owner_token=None, manual_auth_identity=None):
    """Reserve a bounded operation that executes in the API process, not RQ."""
    validate_operation_type(kind)
    if kind not in INLINE_KINDS or kind in QUEUES:
        raise ValueError("Unsupported inline operation kind")
    recovery_metadata = {}
    if owner_token is not None or manual_auth_identity is not None:
        if (kind != "MANUAL_AUTH" or not isinstance(owner_token, str)
                or len(owner_token) != 64 or not isinstance(manual_auth_identity, dict)
                or set(manual_auth_identity) != {"profile_id", "attempt_id"}
                or any(not isinstance(value, str) or not value.strip()
                       for value in manual_auth_identity.values())):
            raise ValueError("Invalid manual browser ownership")
        recovery_metadata["manual_auth_owner"] = {
            **manual_auth_identity, "token_sha256": sha256(owner_token.encode()).hexdigest(),
        }
        from services.applications.browser_process import capture_owner_identity

        recovery_metadata["manual_auth_owner"].update(
            api_process=capture_owner_identity(), api_process_identified=True)
    category = OPERATION_CATEGORIES[kind]
    timestamp = now()
    operation_id = uuid4().hex
    with store.engine.begin() as connection:
        _lock(connection, category)
        # Inline operations are never retried. Manual browser capacity requires
        # confirmed closure; other expired inline operations free capacity.
        _expire_inline(connection, timestamp)
        active = connection.execute(select(func.count()).select_from(m.operations).where(
            m.operations.c.kind.in_(CATEGORY_KINDS[category]),
            _browser_capacity_held())).scalar_one()
        if active >= category_limit(category) or _application_browser_busy(connection, category, kind, entity_id):
            raise OperationConcurrencyLimit(category)
        connection.execute(m.operations.insert().values(
            id=operation_id, kind=kind, entity_id=entity_id, params={},
            state="RUNNING", error=None, updated_at=timestamp, attempt_count=1,
            current_step="PREPARING", progress=1, started_at=timestamp,
            completed_at=None, retry_count=0, recovery_metadata=recovery_metadata,
            cancel_requested=False,
            lease_expires_at=(datetime.now(timezone.utc)
                              + timedelta(seconds=timeout() + 30)).isoformat(),
        ))
    return operation_id


def terminalize_invalid_operation_type(store, connection, row, executable_types):
    """Durably dead-letter a persisted type this boundary cannot execute."""
    try:
        validate_operation_type(row["kind"])
    except ValueError:
        pass
    else:
        if row["kind"] in executable_types:
            return False
    timestamp = now()
    changed = connection.execute(update(m.operations).where(
        m.operations.c.id == row["id"],
        m.operations.c.state.in_(("QUEUED", "RUNNING")),
    ).values(
        state="DEAD_LETTERED",
        error="OPERATION_TYPE_INVALID",
        updated_at=timestamp,
        current_step="FINALIZING",
        completed_at=timestamp,
        dead_lettered_at=timestamp,
        lease_expires_at=None,
        next_attempt_at=None,
        recovery_metadata={"action": "MANUAL_REVIEW"},
    ))
    if changed.rowcount == 1:
        store._audit(connection, row["id"], "OPERATION_DEAD_LETTERED", {
            "state": "DEAD_LETTERED",
            "error": "OPERATION_TYPE_INVALID",
            "attempt_count": int(row["attempt_count"]),
        })
    return True


def record_manual_auth_process(store, operation_id, identity, *, owner_token):
    """Persist one immutable root identity from the admitted browser owner's call."""
    from services.applications.browser_process import valid_identity

    if not valid_identity(identity) or not isinstance(owner_token, str) or len(owner_token) != 64:
        return False
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id, m.operations.c.kind == "MANUAL_AUTH",
            m.operations.c.state == "RUNNING").with_for_update()).mappings().one_or_none()
        if row is None:
            return False
        metadata = row["recovery_metadata"] if isinstance(row["recovery_metadata"], dict) else {}
        owner = metadata.get("manual_auth_owner")
        digest = owner.get("token_sha256") if isinstance(owner, dict) else None
        if (not isinstance(digest, str) or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)
                or any(not isinstance(owner.get(key), str) or not owner[key].strip()
                       for key in ("profile_id", "attempt_id"))
                or not compare_digest(sha256(owner_token.encode()).hexdigest(), digest)):
            return False
        if "process" in owner:
            return owner["process"] == identity and owner.get("process_identified") is True
        if "process_identified" in owner:
            return False
        connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
            recovery_metadata={**metadata, "manual_auth_owner": {
                **owner, "process": dict(identity), "process_identified": True}},
            updated_at=now()))
        store._audit(connection, operation_id, "MANUAL_AUTH_PROCESS_IDENTIFIED",
                     {"profile_id": owner["profile_id"], "attempt_id": owner["attempt_id"]})
        return True


def finish_inline(store, operation_id, state, error=None, *, browser_closed=False, owner_token=None):
    if state not in ("COMPLETED", "CANCELLED", "FAILED", "BLOCKED"):
        raise ValueError("Invalid inline operation terminal state")
    if state == "BLOCKED" and browser_closed:
        raise ValueError("Confirmed browser closure cannot retain blocked capacity")
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = connection.execute(select(
            m.operations.c.id, m.operations.c.entity_id,
            m.operations.c.state, m.operations.c.cancel_requested, m.operations.c.kind, m.operations.c.error,
            m.operations.c.recovery_metadata,
        ).where(m.operations.c.id == operation_id,
                m.operations.c.kind.in_(INLINE_KINDS)).with_for_update()).one_or_none()
        if row is None or (row.state != "RUNNING" and not (
                row.kind == "MANUAL_AUTH" and row.state == "BLOCKED"
                and row.error == "BROWSER_RELEASE_UNCONFIRMED")):
            return False
        if state == "BLOCKED" and (row.kind != "MANUAL_AUTH" or error != "BROWSER_RELEASE_UNCONFIRMED"):
            raise ValueError("Only uncertain manual browser release can retain inline capacity")
        if row.kind == "MANUAL_AUTH" and browser_closed:
            # A closure flag is meaningful only from the admitted call. Unknown
            # legacy owners remain held; this is not crashed-browser exit proof.
            metadata = row.recovery_metadata if isinstance(row.recovery_metadata, dict) else {}
            owner = metadata.get("manual_auth_owner")
            digest = owner.get("token_sha256") if isinstance(owner, dict) else None
            if (not isinstance(owner_token, str) or len(owner_token) != 64
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(character not in "0123456789abcdef" for character in digest)
                    or any(not isinstance(owner.get(key), str) or not owner[key].strip()
                           for key in ("profile_id", "attempt_id"))
                    or not compare_digest(sha256(owner_token.encode()).hexdigest(), digest)):
                return False
            if any(key in owner for key in ('tree_observer', 'tree_retention', 'tree_closure')):
                from services.applications.manual_auth_recovery import confirmed_tree_closure

                if not confirmed_tree_closure(row._mapping):
                    connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                        state="BLOCKED", error="BROWSER_RELEASE_UNCONFIRMED", updated_at=now(),
                        current_step="FINALIZING", completed_at=None, lease_expires_at=None))
                    return False
            if "process" in owner or "process_identified" in owner:
                from services.applications.browser_process import process_status

                if owner.get("process_identified") is not True or process_status(owner.get("process")) != "EXITED":
                    connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(
                        state="BLOCKED", error="BROWSER_RELEASE_UNCONFIRMED", updated_at=now(),
                        current_step="FINALIZING", completed_at=None, lease_expires_at=None))
                    return False
        if row.kind == "MANUAL_AUTH" and not browser_closed:
            state, error = "BLOCKED", "BROWSER_RELEASE_UNCONFIRMED"
        if row.cancel_requested and state == "COMPLETED":
            state, error = "CANCELLED", "CANCEL_REQUESTED"
        finished_at = now()
        completed = state == "COMPLETED"
        progress_values = {"progress": 100} if completed else {}
        connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.kind.in_(INLINE_KINDS),
            m.operations.c.state == row.state,
        ).values(state=state, error=error, updated_at=finished_at,
                 current_step="COMPLETED" if completed else "FINALIZING",
                 completed_at=finished_at, lease_expires_at=None, **progress_values))
        if row.kind == "MANUAL_AUTH" and browser_closed:
            store._audit(connection, operation_id, "MANUAL_AUTH_OWNER_RELEASED",
                         {"profile_id": owner["profile_id"], "attempt_id": owner["attempt_id"],
                          "state": state})
        return True


def inline_cancel_requested(store, operation_id):
    with store.engine.connect() as connection:
        row = connection.execute(select(
            m.operations.c.cancel_requested, m.operations.c.state,
        ).where(m.operations.c.id == operation_id,
                m.operations.c.kind.in_(INLINE_KINDS))).one_or_none()
    return row is None or row.cancel_requested or row.state != "RUNNING"


def check_cancelled(store, operation_id, attempt_count=None, local_cancellation=None):
    """Stop a worker whose durable authority ended, even before recovery runs."""
    if (local_cancellation is not None
            and threading.current_thread().name in {
                "mjobs-request-deadline", "mjobs-greenhouse-cancellation",
                "mjobs-remotive-cancellation", "mjobs-remoteok-cancellation",
                "mjobs-wwr-cancellation",
            }):
        # The staged token pauses this watcher's SQLite polling, but only a
        # committed transaction authorizes request-owned I/O interruption.
        if local_cancellation.wait_for_commit():
            raise OperationCancelled("Operation no longer authorized to continue")
        if local_cancellation.pending():
            # The bounded wait slice expired while the cancellation transaction
            # is still unresolved. Skip the durable read for this slice instead
            # of stalling without a bound or contending with the in-flight
            # SQLite writer; the watcher loop retries on its next poll.
            return
        # Execution threads always read the durable row below.
    row = _read_operation_control(store, operation_id)
    if (row.cancel_requested or row.state != "RUNNING"
            or not row.lease_expires_at or row.lease_expires_at <= now()
            or (attempt_count is not None and row.attempt_count != attempt_count)):
        raise OperationCancelled("Operation no longer authorized to continue")
    if row.kind == "APPLY_MOCK":
        from services.applications.automation_mode_gate import automation_mode_value_blocker
        from services.applications.attempt_history import AttemptConflict

        blocker = automation_mode_value_blocker(
            row.automation_mode, submit=(row.params or {}).get("submit", False),
        )
        if blocker:
            raise AttemptConflict(blocker)


def check_source_transport_cancelled(store, operation_id, attempt_count, local_cancellation, *, timeout):
    """Pause owned source socket polling while a durable local cancel is pending.

    A committed local cancellation can interrupt the request immediately. Failed
    or absent local attempts still require the same bounded durable row read.
    This is not an authorization shortcut for execution or persistence paths.
    """
    if local_cancellation is not None:
        if local_cancellation.wait_for_commit(timeout=timeout):
            raise OperationCancelled("Operation no longer authorized to continue")
        if local_cancellation.pending():
            # The cancellation transaction is still resolving. Keep socket
            # polling paused without issuing a durable read that would contend
            # with the in-flight SQLite writer; the next poll observes its
            # outcome once it resolves.
            return
    check_cancelled(store, operation_id, attempt_count, local_cancellation)


def _read_operation_control(store, operation_id):
    """Bound SQL lock contention on this read's owned connection.

    Store queue pools separately limit capacity waiting to one second, and
    Store lifecycle bounds cover connect/DNS, pre-ping, network, reset and
    finalization. The owned dispatch budgets for checkout and all statements
    together, while each lifecycle call retains its own limit. This read never
    changes shared engine configuration or authorizes cancellation on failure.
    """
    try:
        bounded = getattr(store, "run_bounded", None)
        if callable(bounded):
            return bounded(lambda: _read_operation_control_owned(store, operation_id))
        return _read_operation_control_owned(store, operation_id)
    except (DBAPIError, PoolTimeoutError, DatabaseOperationTimeout):
        raise OperationControlUnavailable() from None


def _read_operation_control_owned(store, operation_id):
    with store.engine.connect() as connection:
        previous_busy_timeout = None
        retry_budget = 0
        try:
            if connection.dialect.name == "postgresql":
                # pg_settings reports both limits in milliseconds. Preserve
                # a stricter configured value; zero means unlimited.
                connection.execute(text(
                    "SELECT set_config(name, "
                    "CAST(LEAST(NULLIF(setting, '0')::integer, :budget) AS text), true) "
                    "FROM pg_settings WHERE name IN ('lock_timeout', 'statement_timeout')"
                ), {"budget": 100})
            elif connection.dialect.name == "sqlite":
                # In-memory SingletonThreadPool checkouts may share an
                # already active DBAPI transaction. Reject before autobegin
                # or PRAGMA so closing this borrowed scope cannot roll back
                # another caller's uncommitted state.
                if connection.connection.driver_connection.in_transaction:
                    raise OperationControlUnavailable()
                previous_busy_timeout = connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
                # Share a single lock-wait budget between at most two reads.
                # Preserve immediate and 1 ms settings without a second poll.
                if previous_busy_timeout > 1:
                    budget = min(previous_busy_timeout, 100)
                    retry_budget = budget - budget // 2
                    connection.exec_driver_sql(f"PRAGMA busy_timeout = {budget // 2}")
            statement = select(
                m.operations.c.cancel_requested, m.operations.c.state,
                m.operations.c.attempt_count, m.operations.c.lease_expires_at,
                m.operations.c.kind, m.operations.c.params,
                m.operations.c.entity_id,
            ).where(m.operations.c.id == operation_id)
            try:
                row = connection.execute(statement).one()
            except DBAPIError as error:
                code = getattr(error.orig, "sqlite_errorcode", None)
                if (not retry_budget or error.connection_invalidated or type(code) is not int
                        or (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                    raise
                connection.exec_driver_sql(f"PRAGMA busy_timeout = {retry_budget}")
                row = connection.execute(statement).one()
            automation_mode = None
            if row.kind == "APPLY_MOCK":
                automation_mode = connection.execute(select(
                    m.application_automation_mode_changes.c.mode,
                ).where(
                    m.application_automation_mode_changes.c.application_id == row.entity_id,
                ).order_by(
                    m.application_automation_mode_changes.c.revision.desc(),
                ).limit(1)).scalar_one_or_none()
            return SimpleNamespace(**dict(row._mapping), automation_mode=automation_mode)
        finally:
            if retry_budget and not connection.invalidated:
                # The value came from SQLite's integer PRAGMA, never input.
                connection.exec_driver_sql(f"PRAGMA busy_timeout = {int(previous_busy_timeout)}")
            # PostgreSQL SET LOCAL is reverted by the owned rollback/close.


def company_refresh_saved(connection, operation):
    """Read the import transaction's receipt without reversing its lock order.

    Callers hold the operation lock. The source/monitor pointer can change after
    a later refresh, so only the immutable, exactly bound audit is authoritative.
    """
    if operation['kind'] == 'COMPANY_DISCOVER':
        # Ordinary public-company work has no fixture receipt. Avoid loading
        # that bridge on its cancellation path; present malformed markers must
        # still reach the helper's exact receipt validation.
        if 'fixture_monitoring' not in (operation.get('params') or {}):
            return False
        from services.company_discovery.fixture_monitoring import fixture_refresh_saved
        return fixture_refresh_saved(connection, operation)
    if operation['kind'] != 'COMPANY_SOURCE_REFRESH':
        return False
    params = operation.get('params')
    if not isinstance(params, dict):
        params = {}
    admission_row = connection.execute(select(m.audit.c.id).where(
        m.audit.c.entity_id == operation.get('entity_id'),
        m.audit.c.action == 'COMPANY_SOURCE_VERIFY_REQUEST',
        m.audit.c.payload['operation_id'].as_string() == operation.get('id')).limit(1)).first()
    if admission_row or any(key in params for key in ('execution_mode', 'verification', 'verify_only', 'mode')):
        try:
            from services.company_discovery.monitoring import _read_verify_receipt, _validated_verify_authority
            _, spec = _validated_verify_authority(connection, operation)
        except (TypeError, ValueError, KeyError):
            return False
        return _read_verify_receipt(connection, operation, spec) is not None
    payload = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.action == 'COMPANY_SOURCE_REFRESHED',
        m.audit.c.entity_id == operation['entity_id'],
        m.audit.c.payload['company_source_id'].as_string() == operation['entity_id'],
        m.audit.c.payload['operation_id'].as_string() == operation['id']).limit(1)).scalar_one_or_none()
    if not isinstance(payload, dict):
        return False
    if 'ats_endpoint_observation' not in payload and 'feed_declaration' not in payload:
        return True
    from services.company_discovery.monitoring import _refresh_receipt_observation
    source = connection.execute(select(m.company_sources).where(
        m.company_sources.c.id == operation['entity_id'])).mappings().one_or_none()
    valid, _ = _refresh_receipt_observation(
        payload, operation, dict(source) if source is not None else None)
    return valid


def dry_run_saved(connection, operation):
    """Recognize committed verification without replay or application locks.

    The receipt writer fences the operation attempt in the same transaction.
    Recovery holds the operation lock, so only its exactly bound immutable
    receipt can override a late cancellation or exhausted crash-retry budget.
    """
    if operation["kind"] != "APPLICATION_DRY_RUN":
        return False
    params = operation["params"]
    if (not isinstance(params, dict) or params.get("context") != "CONTROLLED_FIXTURE"
            or params.get("application_id") != operation["entity_id"]):
        return False
    expected = {key: params.get(key) for key in (
        "application_id", "profile_id", "fingerprint", "context",
        "template_id", "template_sha256",
    )}
    expected["operation_id"] = operation["id"]
    if any(not isinstance(value, str) or not value for value in expected.values()):
        return False
    payload = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.id == identity("APPLICATION_DRY_RUN", operation["id"]),
        m.audit.c.action == "APPLICATION_DRY_RUN",
        m.audit.c.entity_id == operation["entity_id"],
    )).scalar_one_or_none()
    return (isinstance(payload, dict)
            and all(payload.get(key) == value for key, value in expected.items())
            and payload.get("verification") == "BROWSER_SELECTED_BYTES"
            and payload.get("provider_acceptance_claimed") is False
            and payload.get("submission_enabled") is False
            and isinstance(payload.get("documents"), list)
            and isinstance(payload.get("pages"), list))


def request_cancel(store, operation_id):
    local_cancellation = None
    try:
        with store.engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            initial = connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id)).mappings().one()
            verify_candidate = False
            if initial['kind'] == 'COMPANY_SOURCE_REFRESH':
                from services.company_discovery.monitoring import (
                    is_verify_terminal_candidate, lock_verify_monitor_rows,
                )
                verify_candidate = is_verify_terminal_candidate(connection, initial)
                if verify_candidate:
                    lock_verify_monitor_rows(connection, initial['entity_id'])
            row = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id).with_for_update()).mappings().one())
            if (verify_candidate and (row['kind'] != initial['kind'] or row['entity_id'] != initial['entity_id'])):
                raise OperationActionError('OPERATION_CHANGED')
            if row['state'] in {'QUEUED', 'RUNNING'} and company_refresh_saved(connection, row):
                return {**row, 'reason': 'REFRESH_ALREADY_SAVED'}
            if row['kind'] == 'APPLICATION_DRY_RUN' and row['state'] in {'QUEUED', 'RUNNING'}:
                if dry_run_saved(connection, row):
                    return {**row, 'reason': 'VERIFICATION_ALREADY_SAVED'}
            if row['kind'] == 'APPLICATION_FORM_REVIEW' and row['state'] in {'QUEUED', 'RUNNING'}:
                from workers.application_form_review import form_review_saved
                if form_review_saved(connection, row):
                    return {**row, 'reason': 'FORM_REVIEW_ALREADY_SAVED'}
            if row["kind"] == "APPLY_MOCK":
                application = connection.execute(select(m.applications).where(m.applications.c.id == row["entity_id"]).with_for_update()).mappings().one()
                if application["state"] in ("SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED"):
                    return {**row, "reason": "RECONCILIATION_REQUIRED"}
            if row["state"] not in ("QUEUED", "RUNNING"):
                return {**row, "reason": "TERMINAL_OPERATION"}
            timestamp = now()
            queued_cancel = row["state"] == "QUEUED"
            values = {"cancel_requested": True,
                      "state": "CANCELLED" if queued_cancel else row["state"],
                      "updated_at": timestamp}
            if queued_cancel:
                values.update(completed_at=timestamp, current_step="FINALIZING",
                              next_attempt_at=None,
                              recovery_metadata={"action": "NONE"})
            connection.execute(update(m.operations).where(m.operations.c.id == operation_id).values(**values))
            if verify_candidate:
                from services.company_discovery.monitoring import release_verify_monitor_pointer
                release_verify_monitor_pointer(connection, row, values['state'], row['attempt_count'])
            if not queued_cancel and row["kind"] in {
                    "AI_EVALUATE_QUEUED", "DISCOVER", "COMPANY_DISCOVER",
                    "COMPANY_SOURCE_REFRESH", "BROWSER_COLLECTION_DIAGNOSTIC"}:
                # Pause request-watchdog reads while this transaction resolves,
                # including source watchers that could delay the SQLite commit.
                # Request-owned I/O remains live until commit succeeds.
                local_cancellation = _stage_operation_cancellation(operation_id)
            store._audit(connection, operation_id, "CANCELLATION_REQUESTED", {})
            result = {**row, **values}
    except BaseException:
        # Process-control exits must also release the local wait. Treat the
        # outcome as uncommitted here; durable state remains authoritative
        # and the original exception still propagates.
        if local_cancellation is not None:
            local_cancellation.resolve(False)
        raise
    if local_cancellation is not None:
        local_cancellation.resolve(True)
    return result


def retry_dead_letter(store, operation_id):
    """Explicitly requeue a dead letter without changing its idempotency identity."""
    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Read identity without locking, then use the same parent fence as
        # deletion and normal outbox admission. Keep profile -> operation lock
        # order so a concurrent scheduler cannot deadlock against a retry.
        initial = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id)).mappings().one_or_none()
        if initial is None:
            raise OperationActionError("OPERATION_NOT_FOUND")
        if initial["state"] != "DEAD_LETTERED":
            raise OperationActionError("OPERATION_NOT_DEAD_LETTERED")
        if initial["kind"] not in QUEUES or initial["kind"] in NON_RETRYABLE_KINDS:
            raise OperationActionError("OPERATION_NOT_RETRYABLE")
        fence_saved_search_admission(
            connection, initial["kind"], initial["entity_id"], initial["params"])
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
        if row is None:
            raise OperationActionError("OPERATION_NOT_FOUND")
        if any(row[key] != initial[key] for key in ("kind", "entity_id", "params")):
            raise OperationActionError("OPERATION_NOT_RETRYABLE")
        if row["state"] != "DEAD_LETTERED":
            raise OperationActionError("OPERATION_NOT_DEAD_LETTERED")
        if row["kind"] not in QUEUES or row["kind"] in NON_RETRYABLE_KINDS:
            raise OperationActionError("OPERATION_NOT_RETRYABLE")
        if row["kind"] == "APPLY_MOCK":
            from services.applications.run_requests import application_retry_blocker
            blocker = application_retry_blocker(connection, row)
            if blocker:
                raise OperationActionError(blocker)
        elif row["kind"] == "APPLICATION_DRY_RUN":
            from services.applications.automation_mode_gate import dry_run_retry_blocker
            blocker = dry_run_retry_blocker(connection, row)
            if blocker:
                raise OperationActionError(blocker)
        values = {"state": "QUEUED", "cancel_requested": False,
                  "next_attempt_at": None,
                  "lease_expires_at": None, "updated_at": timestamp,
                  "current_step": "RETRYING", "completed_at": None,
                  "retry_count": row["retry_count"] + 1,
                  "recovery_metadata": {"action": "RETRY"}}
        saved_category = _saved_error_category(row)
        if saved_category is not None:
            values["recovery_metadata"]["error_category"] = saved_category
        changed = connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.state == "DEAD_LETTERED").values(**values))
        if changed.rowcount != 1:
            raise OperationActionError("OPERATION_NOT_DEAD_LETTERED")
        store._audit(connection, operation_id, "DEAD_LETTER_RETRY_REQUESTED", {
            "attempt_count": int(row["attempt_count"]),
            "reason": row["error"],
        })
    return {"operation_id": operation_id, "state": "QUEUED"}


def discard_dead_letter(store, operation_id):
    """Explicitly discard a dead letter while retaining its row and audit history."""
    timestamp = now()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        row = connection.execute(select(m.operations).where(
            m.operations.c.id == operation_id).with_for_update()).mappings().one_or_none()
        if row is None:
            raise OperationActionError("OPERATION_NOT_FOUND")
        if row["state"] != "DEAD_LETTERED":
            raise OperationActionError("OPERATION_NOT_DEAD_LETTERED")
        values = {"state": "DISCARDED", "discarded_at": timestamp,
                  "lease_expires_at": None, "updated_at": timestamp,
                  "completed_at": timestamp, "current_step": "FINALIZING",
                  "recovery_metadata": {"action": "MANUAL_REVIEW"}}
        saved_category = _saved_error_category(row)
        if saved_category is not None:
            values["recovery_metadata"]["error_category"] = saved_category
        changed = connection.execute(update(m.operations).where(
            m.operations.c.id == operation_id,
            m.operations.c.state == "DEAD_LETTERED").values(**values))
        if changed.rowcount != 1:
            raise OperationActionError("OPERATION_NOT_DEAD_LETTERED")
        store._audit(connection, operation_id, "DEAD_LETTER_DISCARDED", {
            "attempt_count": int(row["attempt_count"]),
            "reason": row["error"],
        })
    return {"operation_id": operation_id, "state": "DISCARDED"}


def recover_expired(store):
    timestamp = now()
    recovery_started_at = time.monotonic()
    completed_dry_runs = []
    with store.engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # SKIP LOCKED does not cover later application/receipt locks. Bound
            # each lock wait to one second, preserving stricter session limits.
            # SET LOCAL restores the setting on this transaction's commit/rollback.
            connection.execute(text(
                "SELECT set_config('lock_timeout', "
                "CAST(LEAST(NULLIF(setting, '0')::integer, :budget) AS text), true) "
                "FROM pg_settings WHERE name = 'lock_timeout'"
            ), {"budget": 1000})
        elif connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        # Verify terminalization uses the same source -> monitor -> operation
        # lock order as its rate reservation and receipt writer. Keep these
        # candidates out of the generic operation-first recovery sweep.
        from services.company_discovery.monitoring import (
            is_verify_terminal_candidate, lock_verify_monitor_rows,
            release_verify_monitor_pointer,
        )
        verify_ids = []
        expired_verify_candidates = list(connection.execute(select(m.operations).where(
            m.operations.c.kind == 'COMPANY_SOURCE_REFRESH',
            m.operations.c.state == 'RUNNING',
            or_(m.operations.c.lease_expires_at <= timestamp,
                m.operations.c.lease_expires_at.is_(None)),
        )).mappings())
        for candidate in expired_verify_candidates:
            if not is_verify_terminal_candidate(connection, candidate):
                continue
            verify_ids.append(candidate['id'])
            lock_verify_monitor_rows(connection, candidate['entity_id'])
            row = connection.execute(select(m.operations).where(
                m.operations.c.id == candidate['id']).with_for_update()).mappings().one_or_none()
            if (row is None or row['kind'] != candidate['kind']
                    or row['entity_id'] != candidate['entity_id']):
                continue
            if (row['state'] != 'RUNNING'
                    or (row['lease_expires_at'] and row['lease_expires_at'] > timestamp)):
                continue
            if row['cancel_requested']:
                state, error = 'CANCELLED', 'CANCEL_REQUESTED'
            else:
                state, error = (('QUEUED', 'LEASE_EXPIRED') if row['attempt_count'] < MAX_ATTEMPTS
                                else ('DEAD_LETTERED', 'RETRY_LIMIT'))
            result_saved = company_refresh_saved(connection, row)
            if result_saved:
                state, error = 'COMPLETED', None
            values = {'state': state, 'error': error, 'lease_expires_at': None,
                'updated_at': timestamp, 'current_step': 'RETRY_WAIT' if state == 'QUEUED'
                    else 'COMPLETED' if state == 'COMPLETED' else 'RECOVERING',
                'retry_count': row['retry_count'] + (1 if state == 'QUEUED' else 0),
                'completed_at': None if state == 'QUEUED' else timestamp,
                'next_attempt_at': None,
                'recovery_metadata': {'action': 'NONE' if state == 'COMPLETED'
                    else 'RESUME' if state == 'QUEUED' else 'MANUAL_REVIEW'}}
            saved_category = _saved_error_category(row)
            if saved_category is not None and state not in {'COMPLETED', 'CANCELLED'}:
                values['recovery_metadata']['error_category'] = saved_category
            if state == 'DEAD_LETTERED':
                values['dead_lettered_at'] = timestamp
            if state == 'COMPLETED':
                values['progress'] = 100
            if result_saved:
                values['cancel_requested'] = False
            connection.execute(update(m.operations).where(
                m.operations.c.id == row['id'], m.operations.c.state == 'RUNNING',
                m.operations.c.attempt_count == row['attempt_count']).values(**values))
            store._audit(connection, row['id'],
                'OPERATION_DEAD_LETTERED' if state == 'DEAD_LETTERED' else 'LEASE_RECOVERY', {
                    'state': state, 'error': error, 'attempt_count': int(row['attempt_count']),
                })
            if state in {'CANCELLED', 'FAILED', 'BLOCKED', 'DEAD_LETTERED'} and not result_saved:
                release_verify_monitor_pointer(connection, row, state, row['attempt_count'])

        # Queued workers without a lease have no execution authority. Inline
        # browser ownership retains its separate proof-of-closure policy.
        query = select(m.operations).where(
            m.operations.c.state == "RUNNING",
            or_(m.operations.c.lease_expires_at <= timestamp,
                (m.operations.c.kind.in_(tuple(QUEUES)) &
                 m.operations.c.lease_expires_at.is_(None))),
        )
        if verify_ids:
            query = query.where(m.operations.c.id.not_in(verify_ids))
        rows = list(connection.execute(query.with_for_update(skip_locked=True)).mappings())
        for row in rows:
            ai_retry = None
            # Do not overwrite a dedicated inert claim's owner or replay it.
            if is_inert_lever_operation(connection, row):
                continue
            if row["kind"] == "MANUAL_AUTH":
                # Cleanup by the original owning call is the only automatic
                # release. A crashed owner requires separately proven cleanup.
                connection.execute(update(m.operations).where(m.operations.c.id == row["id"]).values(
                    state="BLOCKED", error="BROWSER_RELEASE_UNCONFIRMED",
                    updated_at=timestamp, current_step="FINALIZING"))
                continue
            if row["kind"] in INLINE_KINDS:
                state, error = "FAILED", "LEASE_EXPIRED"
            elif row["kind"] in NON_RETRYABLE_KINDS:
                state, error = "DEAD_LETTERED", "LEASE_EXPIRED"
            else:
                state, error = ("QUEUED", "LEASE_EXPIRED") if row["attempt_count"] < MAX_ATTEMPTS else ("DEAD_LETTERED", "RETRY_LIMIT")
            if row["cancel_requested"]:
                state, error = "CANCELLED", "CANCEL_REQUESTED"
            elif row['kind'] == 'AI_EVALUATE_QUEUED':
                states = connection.execute(select(m.ai_evaluation_batches.c.candidate_states).where(
                    m.ai_evaluation_batches.c.id == row['id'])).scalar_one()
                if any(value.get('state') == 'CALL_STARTED' for value in states.values()):
                    state, error = 'BLOCKED', 'AI_PROVIDER_OUTCOME_UNKNOWN'
                else:
                    from services.ai.durable_evaluation import DurableEvaluationNotSentRetry
                    from workers.retries import ai_not_sent_retry_plan
                    unsent = [(candidate_id, value) for candidate_id, value in states.items()
                              if isinstance(value, dict) and value.get('state') == 'NOT_SENT']
                    if unsent:
                        candidate_id, checkpoint = unsent[0]
                        failure = DurableEvaluationNotSentRetry(
                            candidate_id, checkpoint.get('attempt'), checkpoint.get('error_code'))
                        ai_retry = ai_not_sent_retry_plan(connection, row, failure, timestamp)
                        if ai_retry is None:
                            state, error = 'BLOCKED', 'AI_PROVIDER_NOT_SENT'
                        else:
                            state, error = 'QUEUED', ai_retry['error']
            if row["kind"] == "APPLY_MOCK":
                application = connection.execute(select(m.applications).where(m.applications.c.id == row["entity_id"]).with_for_update()).mappings().one()
                if application["state"] == "CONFIRMED":
                    state, error = "COMPLETED", None
                elif application["state"] in ("SUBMITTING", "SUBMISSION_UNCONFIRMED"):
                    # Retain application state; this retry can only look up a receipt.
                    state, error = ("QUEUED", "RECONCILIATION_REQUIRED") if row["attempt_count"] < MAX_ATTEMPTS else ("BLOCKED", "RECONCILIATION_REQUIRED")
                else:
                    from services.applications.run_requests import application_retry_blocker
                    blocker = application_retry_blocker(connection, row)
                    if blocker:
                        state, error = "BLOCKED", blocker
                        if blocker == "APPLICATION_REVIEW_REQUIRED":
                            error = "PRE_SUBMIT_REVIEW_REQUIRED"
                            from services.applications.state_machine import is_transition_allowed
                            if is_transition_allowed(application["state"], "REVIEW_REQUIRED"):
                                connection.execute(update(m.applications).where(
                                    m.applications.c.id == application["id"],
                                    m.applications.c.state == application["state"],
                                ).values(state="REVIEW_REQUIRED"))
            result_saved = company_refresh_saved(connection, row) or dry_run_saved(connection, row)
            if row["kind"] == "APPLICATION_FORM_REVIEW":
                from workers.application_form_review import form_review_saved

                result_saved = form_review_saved(connection, row)
            if result_saved:
                state, error = "COMPLETED", None
            values = {"state": state, "error": error, "lease_expires_at": None,
                      "updated_at": timestamp,
                      "current_step": "RECOVERING",
                      "retry_count": row["retry_count"] + (1 if state == "QUEUED" else 0),
                      "recovery_metadata": {"action": "RESUME" if state == "QUEUED" else "MANUAL_REVIEW"}}
            if ai_retry is not None:
                values.update(ai_retry, current_step='RETRY_WAIT',
                              retry_count=row['retry_count'] + 1)
            if result_saved:
                values.update(cancel_requested=False, recovery_metadata={"action": "NONE"})
            saved_category = _saved_error_category(row)
            if saved_category is not None and state not in {"COMPLETED", "CANCELLED"}:
                values["recovery_metadata"] = {
                    **values["recovery_metadata"], "error_category": saved_category}
            if state in {"COMPLETED", "CANCELLED", "FAILED", "BLOCKED", "DEAD_LETTERED"}:
                values["completed_at"] = timestamp
                if state == "COMPLETED":
                    values["current_step"] = "COMPLETED"
                    values["progress"] = 100
            if state == "DEAD_LETTERED":
                values["dead_lettered_at"] = timestamp
            connection.execute(update(m.operations).where(
                m.operations.c.id == row["id"]).values(**values))
            action = "OPERATION_DEAD_LETTERED" if state == "DEAD_LETTERED" else "LEASE_RECOVERY"
            store._audit(connection, row["id"], action, {
                "state": state, "error": error, "attempt_count": int(row["attempt_count"]),
            })
            if (state == "DEAD_LETTERED" and row["kind"] == "PREPARE"
                    and isinstance(row["params"].get("job_id"), str)):
                record_application_preparation_event(
                    connection, "APPLICATION_FAILED", row["entity_id"],
                    row["params"]["job_id"], row["id"])
            if state == "COMPLETED" and row["kind"] == "APPLICATION_DRY_RUN":
                completed_dry_runs.append({**row, **values})
    # A receipt recovery replaces worker finalization, including its terminal
    # event. Emit only after the durable transaction commits. A repeated sweep
    # or duplicate worker cannot select the completed operation a second time.
    # Process death after commit can lose this best-effort sink event; the
    # committed receipt/state/audit remain the durable recovery authority.
    for operation in completed_dry_runs:
        try:
            context = resolve_operation_log_context(store, operation)
        except Exception:
            # Context enrichment is read-only and best effort; never expose
            # lookup diagnostics or undo/replay already committed verification.
            context = {}
        try:
            log_operation_finished(
                {**operation, "log_context": context}, "COMPLETED", None,
                time.monotonic() - recovery_started_at,
            )
        except Exception:
            # The durable receipt/state/audit remain authoritative if a sink
            # fails. Never reopen work or block dispatch to retry a log write.
            pass
    return len(rows)
