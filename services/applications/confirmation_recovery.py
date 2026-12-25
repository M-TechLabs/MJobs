"""Explicit read-only MOCK receipt reconciliation; never launches or submits.

A missing/unverifiable receipt is NOT evidence that submission did not happen.
The durable original attempt remains untouched when a later check succeeds.
"""
from __future__ import annotations

import re
import time

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now
from services.applications.confirmation_detection import (
    detect_confirmation_indicators,
    extract_confirmation_capture,
)
from services.applications.state_machine import is_transition_allowed
from services.discovery.pipeline import MockClient

ACTION = "APPLICATION_CONFIRMATION_CHECKED_V1"
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class ConfirmationConflict(ValueError):
    pass


class _TimeoutAwareReceiptClient:
    """Keep provider read timeouts distinct from a valid empty receipt lookup."""

    def __init__(self, client):
        self.client = client
        self.timed_out = False

    @property
    def origin(self):
        return self.client.origin

    def check(self):
        return self.client.check()

    def allowed(self, url):
        return self.client.allowed(url)

    def get(self, url):
        try:
            return self.client.get(url)
        except (httpx.TimeoutException, TimeoutError) as error:
            self.timed_out = True
            raise TimeoutError("CONFIRMATION_READ_TIMEOUT") from error


def _application(connection, profile_id, application_id, *, lock=False):
    query = select(m.applications).where(m.applications.c.id == application_id,
                                        m.applications.c.profile_id == profile_id)
    if lock:
        query = query.with_for_update()
    row = connection.execute(query).mappings().one_or_none()
    if row is None:
        raise NoResultFound("APPLICATION_NOT_FOUND")
    return dict(row)


def _route(connection, application):
    return dict(connection.execute(select(m.routes).where(
        m.routes.c.id == application["route_id"])).mappings().one())


def _recovered_attempt_is_fenced(connection, application, running_attempt):
    """Prove that one incomplete browser attempt belongs to a recovered, terminal run."""
    from services.applications.attempt_history import STARTED, _event_id, attempt_id_for_request
    from services.applications.run_requests import current_input_snapshot, input_fingerprint

    operations = list(connection.execute(select(m.operations).where(
        m.operations.c.kind == "APPLY_MOCK",
        m.operations.c.entity_id == application["id"],
    )).mappings())
    linked = [dict(operation) for operation in operations
              if attempt_id_for_request(application["id"], operation["id"]) == running_attempt["id"]]
    if len(linked) != 1:
        return False
    operation = linked[0]
    params = operation.get("params")
    if (not isinstance(params, dict)
            or params.get("submit") is not True
            or params.get("run_contract_version") != 1
            or type(operation.get("attempt_count")) is not int
            or operation["attempt_count"] != 2
            or operation.get("state") not in {"BLOCKED", "COMPLETED"}
            or operation.get("completed_at") is None
            or operation.get("lease_expires_at") is not None
            or operation.get("cancel_requested") is not False):
        return False
    terminal_state = operation["state"]
    terminal_error = "SUBMISSION_UNCONFIRMED" if terminal_state == "BLOCKED" else None
    expected_terminal_metadata = {"action": "MANUAL_REVIEW"} if terminal_state == "BLOCKED" else {"action": "NONE"}
    terminal_payload = {"state": terminal_state, "error": terminal_error, "attempt_count": 2}
    # Support the two exact producer formats without treating extra recovery
    # data as authority. New blocked records must agree across metadata/audit;
    # historical records retain their original category-free proof.
    metadata = operation.get("recovery_metadata")
    if terminal_state == "BLOCKED" and isinstance(metadata, dict) and "error_category" in metadata:
        expected_terminal_metadata["error_category"] = terminal_error
        terminal_payload["error_category"] = terminal_error
    valid_terminal_payloads = (terminal_payload,)
    if terminal_state == "COMPLETED":
        valid_terminal_payloads += ({**terminal_payload, "error_category": None},)
    if (operation.get("error") != terminal_error
            or operation.get("recovery_metadata") != expected_terminal_metadata
            or (terminal_state == "BLOCKED" and operation.get("current_step") != "FINALIZING")
            or (terminal_state == "COMPLETED"
                and (operation.get("current_step") != "COMPLETED" or operation.get("progress") != 100))):
        return False

    snapshot = params.get("input_snapshot")
    fingerprint = params.get("input_fingerprint")
    if (not isinstance(snapshot, dict)
            or not isinstance(fingerprint, str)
            or input_fingerprint(snapshot) != fingerprint):
        return False
    try:
        if current_input_snapshot(connection, application, submit=True) != snapshot:
            return False
    except (KeyError, TypeError, ValueError):
        return False

    started_event = connection.execute(select(m.audit).where(
        m.audit.c.id == _event_id(STARTED, running_attempt["id"]),
        m.audit.c.entity_id == application["id"],
        m.audit.c.action == STARTED,
    )).mappings().one_or_none()
    if started_event is None:
        return False
    started = started_event["payload"]
    if (not isinstance(started, dict)
            or started.get("schema_version") != 1
            or started.get("attempt_id") != running_attempt["id"]
            or started.get("adapter") != "mock-ats"
            or started.get("input_fingerprint") != fingerprint
            or started.get("snapshot") != snapshot):
        return False

    operation_events = list(connection.execute(select(
        m.audit.c.action, m.audit.c.payload,
    ).where(m.audit.c.entity_id == operation["id"])).mappings())
    recovered_before_replay = any(
        event["action"] == "LEASE_RECOVERY"
        and isinstance(event["payload"], dict)
        and event["payload"] == {
            "state": "QUEUED", "error": "RECONCILIATION_REQUIRED", "attempt_count": 1,
        }
        for event in operation_events
    )
    replay_claimed = any(
        event["action"] == "OPERATION_ATTEMPT_STARTED"
        and isinstance(event["payload"], dict)
        and event["payload"].get("attempt_count") == 2
        for event in operation_events
    )
    replay_fenced = any(
        event["action"] == "OPERATION_ATTEMPT_FINISHED"
        and isinstance(event["payload"], dict)
        and event["payload"] in valid_terminal_payloads
        for event in operation_events
    )
    return recovered_before_replay and replay_claimed and replay_fenced


def _guard(connection, application, route):
    if (application["target"] != "MOCK" or route["provider"] != "mock-ats"
            or route.get("tenant") != "example"):
        raise ConfirmationConflict("CONFIRMATION_TARGET_UNSUPPORTED")
    if application["state"] not in {"SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED"}:
        raise ConfirmationConflict("CONFIRMATION_STATE_NOT_ELIGIBLE")
    active_operation = connection.execute(select(m.operations.c.id).where(
        m.operations.c.kind == "APPLY_MOCK", m.operations.c.entity_id == application["id"],
        m.operations.c.state.in_(("QUEUED", "RUNNING"))).limit(1)).first()
    if active_operation is not None:
        raise ConfirmationConflict("CONFIRMATION_EXECUTION_STILL_RESERVED")
    active_attempts = list(connection.execute(select(m.attempts).where(
        m.attempts.c.application_id == application["id"],
        m.attempts.c.state == "RUNNING")).mappings())
    if (active_attempts
            and (len(active_attempts) != 1
                 or not _recovered_attempt_is_fenced(connection, application, active_attempts[0]))):
        raise ConfirmationConflict("CONFIRMATION_EXECUTION_STILL_RESERVED")


def _previous(connection, event_id, application):
    event = connection.execute(select(m.audit.c.payload).where(
        m.audit.c.id == event_id, m.audit.c.entity_id == application["id"],
        m.audit.c.action == ACTION)).scalar_one_or_none()
    if event is None:
        return None
    if event.get("route_id") != application["route_id"]:
        raise ConfirmationConflict("CONFIRMATION_ROUTE_CHANGED")
    route_identity = event.get("route_identity")
    if route_identity != _route_identity(_route(connection, application)):
        raise ConfirmationConflict("CONFIRMATION_ROUTE_CHANGED")
    return {**event["result"], "replayed": True}


def _route_identity(route):
    return {key: route.get(key) for key in ("provider", "tenant", "requisition", "url")}


def _capture_from_receipt(receipt, allowed_url):
    """Validate the four explicit receipt fields through the provider-neutral contract."""
    if not isinstance(receipt, dict) or any(
            receipt.get(key) is None for key in (
                "timestamp", "confirmation_url", "confirmation_text", "reference_number")):
        return None
    return extract_confirmation_capture(
        receipt["confirmation_text"],
        confirmation_url=receipt["confirmation_url"],
        timestamp=receipt["timestamp"],
        observed_reference=receipt["reference_number"],
        allowed_url=allowed_url,
    )


def latest_confirmation_check(store, profile_id, application_id, *, operation_mode):
    """Read the latest saved check without contacting the provider or changing state."""
    if operation_mode != "FIXTURE":
        raise ConfirmationConflict("CONFIRMATION_FIXTURE_ONLY")
    try:
        store.assert_workspace_mode("FIXTURE")
    except ValueError:
        raise ConfirmationConflict("CONFIRMATION_FIXTURE_ONLY") from None
    with store.engine.connect() as connection:
        application = _application(connection, profile_id, application_id)
        event = connection.execute(select(
            m.audit.c.id, m.audit.c.payload,
        ).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).mappings().one_or_none()
        if event is None:
            return None
        payload = event["payload"]
        if (not isinstance(payload, dict)
                or payload.get("schema_version") != 1
                or payload.get("route_id") != application["route_id"]
                or payload.get("route_identity") != _route_identity(_route(connection, application))):
            raise ConfirmationConflict("CONFIRMATION_ROUTE_CHANGED")
        result = payload.get("result")
        if (not isinstance(result, dict)
                or result.get("check_id") != event["id"]
                or result.get("profile_id") != profile_id
                or result.get("application_id") != application_id):
            raise ConfirmationConflict("CONFIRMATION_CHECK_INVALID")
        return {**result, "replayed": True}


def reconcile_confirmation(store, profile_id, application_id, mock_origin,
                           request_id, *, operation_mode):
    if operation_mode != "FIXTURE":
        raise ConfirmationConflict("CONFIRMATION_FIXTURE_ONLY")
    try:
        store.assert_workspace_mode("FIXTURE")
    except ValueError:
        raise ConfirmationConflict("CONFIRMATION_FIXTURE_ONLY") from None
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise ConfirmationConflict("CONFIRMATION_REQUEST_INVALID")
    event_id = identity("confirmation-check-v1", application_id, request_id)
    with store.engine.connect() as connection:
        application = _application(connection, profile_id, application_id)
        prior = _previous(connection, event_id, application)
        if prior is not None:
            return prior
        route = _route(connection, application)
        _guard(connection, application, route)
    deadline = time.monotonic() + 20
    def check():
        if time.monotonic() >= deadline:
            raise TimeoutError("CONFIRMATION_READ_TIMEOUT")
    # The same validated local-origin receipt contract used by the browser flow.
    # No POST, browser, authentication bypass, or retry of the submit step exists.
    from services.applications.mock_adapter import _receipt
    client = MockClient(mock_origin, check=check)
    receipt_client = _TimeoutAwareReceiptClient(client)
    check_unavailable = False
    try:
        if not client.allowed(route["url"]):
            raise ConfirmationConflict("CONFIRMATION_ORIGIN_MISMATCH")
        receipt = _receipt(receipt_client, application, route["requisition"])
        from services.applications.owned_ats_execution import validate_native_receipt
        receipt = validate_native_receipt(store, application, route, client.origin, receipt)
        if isinstance(receipt, dict) and _capture_from_receipt(
                receipt, client.allowed) is None:
            receipt = None
        check_unavailable = receipt_client.timed_out
    except TimeoutError:
        # A timeout says nothing about whether the earlier submit was received.
        # Persist the failed read as evidence without changing application state.
        receipt = None
        check_unavailable = True
    finally:
        client.close()
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current = _application(connection, profile_id, application_id, lock=True)
        prior = _previous(connection, event_id, current)
        if prior is not None:
            return prior
        current_route = _route(connection, current)
        if current["route_id"] != application["route_id"] or any(
                current_route.get(key) != route.get(key)
                for key in ("provider", "tenant", "requisition", "url")):
            raise ConfirmationConflict("CONFIRMATION_ROUTE_CHANGED")
        _guard(connection, current, current_route)
        # Do not downgrade an already confirmed application on a later outage.
        already_confirmed = current["state"] == "CONFIRMED"
        resolved_receipt = current.get("confirmation") if already_confirmed else receipt
        if already_confirmed:
            state = "CONFIRMED"
            status = "CONFIRMED"
        elif check_unavailable:
            state = "SUBMISSION_UNCONFIRMED"
            status = "CHECK_UNAVAILABLE"
        else:
            state = "CONFIRMED" if receipt is not None else "SUBMISSION_UNCONFIRMED"
            status = "CONFIRMED" if receipt is not None else "NO_VERIFIED_RECEIPT"
        timestamp = now()
        public_receipt = None
        if isinstance(resolved_receipt, dict):
            public_receipt = {key: resolved_receipt.get(key)
                              for key in ("reference_number", "timestamp")}
        resolved_capture = _capture_from_receipt(resolved_receipt, client.allowed)
        detected_indicators = (
            list(detect_confirmation_indicators(
                resolved_capture["confirmation_text"]))
            if resolved_capture is not None else []
        )
        result = {"check_id": event_id, "profile_id": profile_id,
                  "application_id": application_id,
                  "status": status,
                  "lookup_failure_code": "CONFIRMATION_READ_TIMEOUT" if check_unavailable else None,
                  "application_state": state, "checked_at": timestamp,
                  "confirmation": public_receipt,
                  "detected_confirmation_indicators": detected_indicators,
                  "provider_receipt_verified": receipt is not None,
                  "confirmation_source": "RECEIPT_LOOKUP" if receipt is not None else (
                      "PREVIOUS_CONFIRMATION" if already_confirmed else "NONE"),
                  "replayed": False, "provider_method": "GET",
                  "browser_started": False, "submission_attempted": False}
        if state != current["state"]:
            if not is_transition_allowed(current["state"], state):
                raise ConfirmationConflict("CONFIRMATION_STATE_CHANGED")
            values = {"state": state, "trace": [*(current.get("trace") or []),
                       "RECONCILE_CONFIRMATION_READ_ONLY"]}
            if receipt is not None:
                values["confirmation"] = receipt
            updated = connection.execute(update(m.applications).where(
                m.applications.c.id == application_id,
                m.applications.c.state == current["state"]).values(**values))
            if updated.rowcount != 1:
                raise ConfirmationConflict("CONFIRMATION_STATE_CHANGED")
        connection.execute(m.audit.insert().values(
            id=event_id, entity_id=application_id, action=ACTION, timestamp=timestamp,
            payload={"schema_version": 1, "route_id": current["route_id"],
                     "route_identity": _route_identity(current_route), "result": result}))
    return result
