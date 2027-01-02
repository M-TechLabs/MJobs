"""Immutable, privacy-bounded execution receipts over the existing attempt schema.

Application and route rows serialize admission. A running attempt is never stolen, even
when its worker disappears. Legacy attempts remain explicitly incomplete; history
is not backfilled from today's route, profile, or application state.
"""
from __future__ import annotations

import hashlib
import json
import re
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.browser_profiles import BrowserProfileUnsafe

STARTED = "APPLICATION_ATTEMPT_STARTED_V1"
FINISHED = "APPLICATION_ATTEMPT_FINISHED_V1"
EXECUTION_CONTEXT_OPENED = "APPLICATION_EXECUTION_CONTEXT_OPENED_V1"
_PHASES = frozenset({
    "NAVIGATE", "DETECT_FORM", "UPLOAD_RESUME", "UPLOAD_SUPPORTING_DOCUMENTS",
    "FILL_CONTACT", "FILL_LOCATION", "ANSWER_STANDARD", "ANSWER_CUSTOM",
    "VALIDATE", "SUBMIT", "VERIFY_CONFIRMATION",
})
_STATUSES = frozenset({"STARTED", "COMPLETED", "FAILED", "BLOCKED"})
_EDITABLE = frozenset({"PREPARED", "DRY_RUN_COMPLETE", "REVIEW_REQUIRED", "AUTH_REQUIRED",
                       "USER_INTERVENTION_REQUIRED"})
_REQUEST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class AttemptConflict(ValueError):
    """A fixed public error code, never a browser exception or form value."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _lock(connection):
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _event_id(action, attempt_id):
    return identity("application-attempt-event-v1", action, attempt_id)


def _steps(values):
    if not isinstance(values, list):
        return []
    return [value for value in values[-100:]
            if isinstance(value, str) and value.count(":") == 1
            and value.split(":")[0] in _PHASES and value.split(":")[1] in _STATUSES]


def input_snapshot(application, route, documents, *, submit=False, supporting_documents=()):
    """Stable v1 input contract shared by queue admission and browser reservation."""
    snapshot = {
        "route_id": application["route_id"],
        "provider": route["provider"], "tenant": route.get("tenant"),
        "requisition": route.get("requisition"),
        "route_url_sha256": hashlib.sha256(route["url"].encode()).hexdigest(),
        "profile_id": application["profile_id"],
        "profile_version": application["profile_version"],
        "document_version": application["document_version"],
        "documents": sorted([{"id": row["id"], "kind": row["kind"],
                               "sha256": row["sha256"]} for row in documents],
                            key=lambda row: (row["kind"], row["id"])),
        "supporting_documents": sorted([
            {"revision_id": item["revision_id"], "sha256": item["sha256"],
             "job_id": item["job_id"]} for item in supporting_documents
        ], key=lambda item: item["revision_id"]),
        "mode": "MOCK_SUBMISSION" if submit else "DRY_RUN",
    }
    return snapshot


def input_fingerprint(snapshot):
    return hashlib.sha256(json.dumps(
        snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def attempt_id_for_request(application_id, request_id):
    return uuid5(NAMESPACE_URL, identity(
        "application-attempt-v1", application_id, request_id)).hex


def _assert_route_available(connection, route_id):
    # Route ownership belongs to the immutable start receipt, not today's mutable
    # application pointer. Unknown legacy ownership must fail closed, not be guessed.
    active = list(connection.execute(select(m.attempts.c.id, m.attempts.c.application_id).where(
        m.attempts.c.state == "RUNNING")).mappings())
    if not active:
        return
    events = {row["id"]: row for row in connection.execute(select(m.audit).where(
        m.audit.c.id.in_([_event_id(STARTED, row["id"]) for row in active]))).mappings()}
    for attempt in active:
        event = events.get(_event_id(STARTED, attempt["id"]))
        payload = event["payload"] if event else None
        snapshot = payload.get("snapshot") if isinstance(payload, dict) else None
        if (not event or event["entity_id"] != attempt["application_id"]
                or event["action"] != STARTED or not isinstance(snapshot, dict)
                or payload.get("schema_version") != 1
                or payload.get("attempt_id") != attempt["id"]
                or not isinstance(snapshot.get("route_id"), str) or not snapshot["route_id"]
                or payload.get("input_fingerprint") != input_fingerprint(snapshot)):
            raise AttemptConflict("APPLICATION_ROUTE_REVIEW_REQUIRED")
        if snapshot["route_id"] == route_id:
            if _confirmed_recovery_released(connection, attempt, snapshot):
                continue
            raise AttemptConflict("APPLICATION_ROUTE_IN_PROGRESS")


def _confirmed_recovery_released(connection, attempt, snapshot):
    # Receipt-only recovery preserves immutable RUNNING history. Reuse the same
    # proof of a terminal, fenced worker that permits explicit reconciliation;
    # a CONFIRMED label alone must never release a potentially live browser.
    from services.applications.confirmation_recovery import _guard, ConfirmationConflict
    application = connection.execute(select(m.applications).where(
        m.applications.c.id == attempt["application_id"])).mappings().one()
    receipt = application.get("confirmation")
    if (application["state"] != "CONFIRMED" or application["route_id"] != snapshot["route_id"]
            or not isinstance(receipt, dict) or receipt.get("application_id") != application["id"]
            or receipt.get("requisition") != snapshot.get("requisition")
            or not isinstance(receipt.get("reference_number"), str)
            or not receipt["reference_number"].startswith("MOCK-")
            or receipt.get("receipt") != receipt["reference_number"]):
        return False
    route = connection.execute(select(m.routes).where(
        m.routes.c.id == snapshot["route_id"])).mappings().one()
    try:
        _guard(connection, application, route)
    except ConfirmationConflict:
        return False
    return True


def start_attempt(store, application, route, documents, *, submit=False, request_id=None,
                  supporting_documents=(), expected_fingerprint=None):
    """Atomically reserve one physical browser execution; replay never opens it.

    Stable caller request IDs are scoped to an application and immutable inputs.
    A retry with different inputs fails closed. A genuinely new execution requires
    a new request ID. Running and failed replays are explicit conflicts.
    """
    request_id = uuid4().hex if request_id is None else request_id
    if not isinstance(request_id, str) or not _REQUEST.fullmatch(request_id):
        raise AttemptConflict("APPLICATION_ATTEMPT_REQUEST_INVALID")
    if type(submit) is not bool:
        raise AttemptConflict("APPLICATION_ATTEMPT_MODE_INVALID")
    if application["target"] != "MOCK" or route["provider"] != "mock-ats":
        raise AttemptConflict("APPLICATION_ATTEMPT_TARGET_UNSUPPORTED")
    snapshot = input_snapshot(application, route, documents, submit=submit,
                              supporting_documents=supporting_documents)
    fingerprint = input_fingerprint(snapshot)
    if expected_fingerprint is not None and expected_fingerprint != fingerprint:
        raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
    # Keep the existing 32-hex attempt-ID contract used by private debug capture.
    if any(item["job_id"] != application["job_id"] for item in supporting_documents):
        raise AttemptConflict("APPLICATION_ATTEMPT_SUPPORTING_SCOPE_MISMATCH")
    attempt_id = attempt_id_for_request(application["id"], request_id)
    with store.engine.begin() as connection:
        # Share the existing worker/manual admission lock before application and
        # route locks, so neither admission can miss a concurrently saved owner.
        from workers.operations import _lock as lock_operation_category
        lock_operation_category(connection, "application_automation")
        # Read the owning profile without a lock, then preserve the shared
        # profile -> application -> route lock order.
        profile_id = connection.execute(select(m.applications.c.profile_id).where(
            m.applications.c.id == application["id"],
        )).scalar_one()
        connection.execute(select(m.profiles.c.id).where(
            m.profiles.c.id == profile_id,
        ).with_for_update()).scalar_one()
        current = connection.execute(select(m.applications).where(
            m.applications.c.id == application["id"]).with_for_update()).mappings().one()
        if current["profile_id"] != profile_id:
            raise AttemptConflict("APPLICATION_ATTEMPT_INPUT_CHANGED")
        for key in ("route_id", "profile_id", "profile_version", "document_version", "target"):
            if current[key] != application[key]:
                raise AttemptConflict("APPLICATION_ATTEMPT_INPUT_CHANGED")
        live_route = connection.execute(select(m.routes).where(
            m.routes.c.id == current["route_id"]).with_for_update()).mappings().one()
        if any(live_route.get(key) != route.get(key)
               for key in ("provider", "tenant", "requisition", "url")):
            raise AttemptConflict("APPLICATION_ATTEMPT_INPUT_CHANGED")
        live_documents = sorted([
            {"id": row["id"], "kind": row["kind"], "sha256": row["sha256"]}
            for row in connection.execute(select(m.documents).where(
                m.documents.c.application_id == current["id"],
                m.documents.c.version == current["document_version"])).mappings()
        ], key=lambda row: (row["kind"], row["id"]))
        if live_documents != snapshot["documents"]:
            raise AttemptConflict("APPLICATION_ATTEMPT_INPUT_CHANGED")
        if expected_fingerprint is not None:
            # Recheck the queue snapshot under the same admission lock, including
            # supporting selection changed during browser preflight.
            from services.applications.run_requests import current_input_snapshot
            if input_fingerprint(current_input_snapshot(connection, current, submit=submit)) != expected_fingerprint:
                raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
        previous = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.id == _event_id(STARTED, attempt_id))).scalar_one_or_none()
        if previous is not None:
            if previous.get("input_fingerprint") != fingerprint:
                raise AttemptConflict("APPLICATION_ATTEMPT_REQUEST_REUSED")
            saved = connection.execute(select(m.attempts.c.state).where(
                m.attempts.c.id == attempt_id)).scalar_one()
            if saved == "RUNNING":
                raise AttemptConflict("APPLICATION_ATTEMPT_IN_PROGRESS")
            if saved not in {"CONFIRMED", "DRY_RUN_COMPLETE"}:
                raise AttemptConflict("APPLICATION_ATTEMPT_REVIEW_REQUIRED")
            return {"id": attempt_id, "replayed": True}
        operation = connection.execute(select(m.operations).where(
            m.operations.c.id == request_id)).mappings().one_or_none()
        if operation is not None:
            if (operation["kind"] != "APPLY_MOCK"
                    or operation["entity_id"] != current["id"]
                    or operation["state"] != "RUNNING"
                    or operation["cancel_requested"]):
                raise AttemptConflict("APPLICATION_RUN_IN_PROGRESS")
            params = operation["params"]
            if not isinstance(params, dict):
                raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
            # The existing worker defaults an omitted legacy mode to dry-run.
            # Versioned intents must continue to carry an explicit boolean.
            operation_submit = (params.get("submit", False)
                                if "run_contract_version" not in params else params.get("submit"))
            if type(operation_submit) is not bool or operation_submit != submit:
                raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
            if "run_contract_version" not in params:
                # Older APPLY_MOCK rows carry only the mode. Keep their existing
                # worker admission path; a partial frozen contract cannot downgrade.
                if "input_snapshot" in params or "input_fingerprint" in params:
                    raise AttemptConflict("APPLICATION_RUN_CONTRACT_UNSUPPORTED")
            else:
                if (type(params["run_contract_version"]) is not int
                        or params["run_contract_version"] != 1):
                    raise AttemptConflict("APPLICATION_RUN_CONTRACT_UNSUPPORTED")
                operation_snapshot = params.get("input_snapshot")
                operation_fingerprint = params.get("input_fingerprint")
                if (not isinstance(operation_snapshot, dict)
                        or operation_snapshot != snapshot
                        or not isinstance(operation_fingerprint, str)
                        or operation_fingerprint != fingerprint
                        or input_fingerprint(operation_snapshot) != operation_fingerprint):
                    raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
            from services.applications.run_requests import _profile_inputs_changed
            if _profile_inputs_changed(
                    connection, current,
                    allow_missing_pinned="run_contract_version" not in params):
                raise AttemptConflict("APPLICATION_RUN_INPUT_CHANGED")
        competing_operation = connection.execute(select(m.operations.c.id).where(
            m.operations.c.entity_id == current["id"],
            or_(
                and_(m.operations.c.kind == "APPLY_MOCK",
                     m.operations.c.state.in_(("QUEUED", "RUNNING"))),
                and_(m.operations.c.kind.in_(
                         ("APPLICATION_FORM_REVIEW", "APPLICATION_DRY_RUN", "MANUAL_AUTH")),
                     m.operations.c.state == "RUNNING"),
                and_(m.operations.c.kind == "MANUAL_AUTH",
                     m.operations.c.state == "BLOCKED",
                     m.operations.c.error == "BROWSER_RELEASE_UNCONFIRMED"),
            ),
            m.operations.c.id != request_id).limit(1)).first()
        if competing_operation is not None:
            raise AttemptConflict("APPLICATION_RUN_IN_PROGRESS")
        if current["state"] not in _EDITABLE:
            raise AttemptConflict("APPLICATION_ATTEMPT_STATE_CHANGED")
        active = connection.execute(select(m.attempts.c.id).where(
            m.attempts.c.application_id == application["id"],
            m.attempts.c.state == "RUNNING").limit(1)).first()
        if active is not None:
            raise AttemptConflict("APPLICATION_ATTEMPT_IN_PROGRESS")
        # Commit the durable owner before opening Chromium; do not hold a database
        # transaction during browser work. Expired worker leases never steal it.
        _assert_route_available(connection, current["route_id"])
        timestamp = now()
        connection.execute(m.attempts.insert().values(
            id=attempt_id, application_id=application["id"], state="RUNNING",
            steps=[], started_at=timestamp))
        connection.execute(m.audit.insert().values(
            id=_event_id(STARTED, attempt_id), entity_id=application["id"],
            action=STARTED, timestamp=timestamp,
            payload={"schema_version": 1, "attempt_id": attempt_id,
                     "adapter": "mock-ats", "input_fingerprint": fingerprint,
                     "browser_session": identity("mock-browser-profile", application["id"]),
                     "snapshot": snapshot}))
    return {"id": attempt_id, "replayed": False}


def timeout_failure_code(error):
    """Return a safe code only for exact, known timeout exception classes.

    The class name ``TimeoutError`` is shared by unrelated providers and the
    built-in type, so name-only classification must remain explicitly
    ambiguous. Module names and exception messages are never persisted.
    """
    if error is None:
        return None
    error_type = type(error)
    try:
        from packages.persistence.bounds import DatabaseOperationTimeout
    except ImportError:
        DatabaseOperationTimeout = None
    if DatabaseOperationTimeout is not None and error_type is DatabaseOperationTimeout:
        return "DATABASE_TIMEOUT"
    if error_type.__name__ != "TimeoutError":
        return None
    try:
        from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
    except ImportError:
        SQLAlchemyTimeoutError = None
    if error_type is SQLAlchemyTimeoutError:
        return "DATABASE_POOL_TIMEOUT"
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    except ImportError:
        PlaywrightTimeoutError = None
    if error_type is PlaywrightTimeoutError:
        return "PLAYWRIGHT_TIMEOUT"
    return "TIMEOUT_UNCLASSIFIED"


def failure_code(error):
    if error is None:
        return None
    # Do not persist error messages: browser exceptions can contain user values,
    # local paths, query strings, or credentials.
    timeout_code = timeout_failure_code(error)
    if timeout_code is not None:
        return timeout_code
    if isinstance(error, BrowserProfileUnsafe):
        return error.code
    return {"OperationCancelled": "OPERATION_CANCELLED",
            "OperationTimedOut": "OPERATION_TIMEOUT",
            "UploadIntegrityError": "UPLOAD_INTEGRITY_FAILED"}.get(type(error).__name__,
                                                   "APPLICATION_EXECUTION_FAILED")


def finish_attempt(store, attempt_id, application, *, error=None):
    """Close an execution without rewriting its earlier immutable input receipt."""
    with store.engine.begin() as connection:
        _lock(connection)
        row = connection.execute(select(m.attempts).where(
            m.attempts.c.id == attempt_id).with_for_update()).mappings().one()
        if row["application_id"] != application["id"]:
            raise AttemptConflict("APPLICATION_ATTEMPT_SCOPE_MISMATCH")
        existing = connection.execute(select(m.audit.c.id).where(
            m.audit.c.id == _event_id(FINISHED, attempt_id))).first()
        if existing is not None:
            return  # Immutable first completion wins; never update it later.
        steps = _steps(row["steps"])
        state = application["state"]
        if error is not None and state not in {
                "CONFIRMED", "SUBMISSION_UNCONFIRMED", "REVIEW_REQUIRED",
                "AUTH_REQUIRED", "USER_INTERVENTION_REQUIRED"}:
            state = "FAILED"
        code = failure_code(error)
        if code is None and state in {"REVIEW_REQUIRED", "AUTH_REQUIRED",
                                     "USER_INTERVENTION_REQUIRED", "SUBMISSION_UNCONFIRMED"}:
            code = state
        confirmation = application.get("confirmation") or {}
        receipt = None
        if state == "CONFIRMED" and isinstance(confirmation, dict):
            reference = confirmation.get("reference_number")
            if isinstance(reference, str) and reference.startswith("MOCK-") and len(reference) <= 200:
                receipt = {"reference_number": reference,
                           "timestamp": confirmation.get("timestamp")}
        timestamp = now()
        payload = {"schema_version": 1, "attempt_id": attempt_id,
                   "state": state, "finished_at": timestamp,
                   "current_step": steps[-1].split(":")[0] if steps else None,
                   "error_code": code, "confirmation": receipt}
        connection.execute(update(m.attempts).where(
            m.attempts.c.id == attempt_id).values(state=state))
        connection.execute(m.audit.insert().values(
            id=_event_id(FINISHED, attempt_id), entity_id=row["application_id"],
            action=FINISHED, payload=payload, timestamp=timestamp))


def record_execution_context_opened(store, attempt_id, application_id):
    """Record an opaque, attempt-bound receipt after a browser context opens."""
    with store.engine.begin() as connection:
        _lock(connection)
        row = connection.execute(select(m.attempts).where(
            m.attempts.c.id == attempt_id).with_for_update()).mappings().one_or_none()
        if row is None or row["application_id"] != application_id:
            raise AttemptConflict("APPLICATION_ATTEMPT_SCOPE_MISMATCH")
        event_id = _event_id(EXECUTION_CONTEXT_OPENED, attempt_id)
        existing = connection.execute(select(m.audit).where(
            m.audit.c.id == event_id)).mappings().one_or_none()
        if existing is not None:
            payload = existing["payload"]
            if (existing["entity_id"] != application_id
                    or existing["action"] != EXECUTION_CONTEXT_OPENED
                    or not isinstance(payload, dict)
                    or payload.get("schema_version") != 1
                    or payload.get("attempt_id") != attempt_id
                    or not isinstance(payload.get("execution_context_ref"), str)
                    or not re.fullmatch(r"[0-9a-f]{32}", payload["execution_context_ref"])):
                raise AttemptConflict("APPLICATION_EXECUTION_CONTEXT_RECEIPT_INVALID")
            return payload["execution_context_ref"]
        started = connection.execute(select(m.audit).where(
            m.audit.c.id == _event_id(STARTED, attempt_id))).mappings().one_or_none()
        started_payload = started["payload"] if started is not None else None
        if (row["state"] != "RUNNING" or started is None
                or started["entity_id"] != application_id or started["action"] != STARTED
                or not isinstance(started_payload, dict)
                or started_payload.get("schema_version") != 1
                or started_payload.get("attempt_id") != attempt_id):
            raise AttemptConflict("APPLICATION_ATTEMPT_NOT_RUNNING")
        receipt = {"schema_version": 1, "attempt_id": attempt_id,
                   "execution_context_ref": uuid4().hex}
        connection.execute(m.audit.insert().values(
            id=event_id, entity_id=application_id, action=EXECUTION_CONTEXT_OPENED,
            timestamp=now(), payload=receipt))
        return receipt["execution_context_ref"]


def read_attempt_history(store, profile_id, application_id):
    """Bounded read-only profile-scoped view, with honest legacy/null metadata."""
    with store.engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id)).mappings().one_or_none()
        if application is None:
            raise NoResultFound("APPLICATION_NOT_FOUND")
        rows = list(connection.execute(select(m.attempts).where(
            m.attempts.c.application_id == application_id).order_by(
                m.attempts.c.started_at.desc(), m.attempts.c.id.desc()).limit(101)).mappings())
        event_ids = [_event_id(action, row["id"]) for row in rows[:100]
                     for action in (STARTED, FINISHED, EXECUTION_CONTEXT_OPENED)]
        from services.applications.upload_integrity import ACTION as UPLOAD_ACTION
        event_ids.extend(identity(UPLOAD_ACTION, row["id"]) for row in rows[:100])
        events = {row["id"]: row["payload"] for row in connection.execute(
            select(m.audit.c.id, m.audit.c.payload).where(m.audit.c.id.in_(event_ids))).mappings()}
        from services.applications.owned_ats_execution import read_native_reviews
        native_reviews = read_native_reviews(connection, application_id, [row["id"] for row in rows[:100]])
        result = []
        for row in rows[:100]:
            started = events.get(_event_id(STARTED, row["id"]), {})
            finished = events.get(_event_id(FINISHED, row["id"]), {})
            execution = events.get(_event_id(EXECUTION_CONTEXT_OPENED, row["id"]), {})
            snapshot = started.get("snapshot", {})
            steps = _steps(row["steps"])
            result.append({
                "attempt_id": row["id"], "application_id": application_id,
                "route_id": snapshot.get("route_id"), "state": row["state"],
                "started_at": row["started_at"], "finished_at": finished.get("finished_at"),
                "adapter": started.get("adapter"),
                "browser_session": started.get("browser_session"),
                "execution_context_ref": execution.get("execution_context_ref"),
                "current_step": steps[-1].split(":")[0] if steps else None,
                "error_code": finished.get("error_code"),
                "confirmation": finished.get("confirmation"),
                "input_fingerprint": started.get("input_fingerprint"),
                "profile_version": snapshot.get("profile_version"),
                "document_version": snapshot.get("document_version"),
                "mode": snapshot.get("mode"), "steps": steps,
                "legacy_metadata": not bool(started),
                "verified_uploads": events.get(identity(UPLOAD_ACTION, row["id"]), {}).get("documents", []),
                "native_fixture": native_reviews.get(row["id"]),
            })
    return {"profile_id": profile_id, "application_id": application_id,
            "attempts": result, "has_more": len(rows) > 100,
            "external_submission_enabled": False}
