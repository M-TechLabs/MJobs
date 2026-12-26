"""User-reported application confirmation recording and readback.

Per owner decision (2026-12-25) for #144 (MJ-REQ-143), the app never guesses
from page wording. Users explicitly confirm that an application was received
and record timestamp, web address, message, and reference number.

Records are stored append-only in ``audit`` with explicit ``USER_REPORTED``
attribution (``detected=False``, ``provider_receipt_verified=False``).
Existing mock receipt behavior, application execution state, and
``applications.confirmation`` remain untouched.
"""
from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm.exc import NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now

ACTION = "APPLICATION_USER_CONFIRMATION_RECORDED_V1"
ATTRIBUTION = "USER_REPORTED"
SOURCE = "USER_REPORTED"
ELIGIBLE_STATES = frozenset({"SUBMITTING", "SUBMISSION_UNCONFIRMED", "CONFIRMED", "EXTERNALLY_APPLIED"})

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CONTROL_OR_WS = re.compile(r"[\s\\\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_MAX_URL_LENGTH = 2048
_MAX_TEXT_LENGTH = 2000
_MAX_REFERENCE_LENGTH = 128
_MAX_TIMESTAMP_LENGTH = 64


def _contains_surrogate(value: str) -> bool:
    return any("\ud800" <= character <= "\udfff" for character in value)


class UserConfirmationValidationError(ValueError):
    """Raised when user-reported confirmation input fails validation."""


class UserConfirmationConflict(ValueError):
    """Raised when a replayed request_id conflicts with a prior record."""


def _validate_request_id(request_id: object) -> str:
    if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
        raise UserConfirmationValidationError("USER_CONFIRMATION_REQUEST_INVALID")
    return request_id


def _validate_confirmed_at(value: object) -> str:
    if not isinstance(value, str) or len(value) > _MAX_TIMESTAMP_LENGTH:
        raise UserConfirmationValidationError("USER_CONFIRMATION_TIMESTAMP_INVALID")
    if _CONTROL.search(value) or _contains_surrogate(value):
        raise UserConfirmationValidationError("USER_CONFIRMATION_TIMESTAMP_INVALID")
    trimmed = value.strip()
    # fromisoformat accepts arbitrary Unicode separators. Limit the separator
    # after an ISO calendar or week date while leaving date/time parsing to it.
    if not re.match(r"[0-9]{4}-?(?:[0-9]{2}-?[0-9]{2}|W[0-9]{2}(?:-?[0-9])?)[T ]", trimmed):
        raise UserConfirmationValidationError("USER_CONFIRMATION_TIMESTAMP_INVALID")
    candidate = trimmed[:-1] + "+00:00" if trimmed.endswith(("Z", "z")) else trimmed
    try:
        parsed = datetime.fromisoformat(candidate)
    except (ValueError, OverflowError):
        raise UserConfirmationValidationError("USER_CONFIRMATION_TIMESTAMP_INVALID") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise UserConfirmationValidationError("USER_CONFIRMATION_TIMESTAMP_INVALID")
    return trimmed


def _validate_confirmation_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > _MAX_URL_LENGTH:
        raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
    if _CONTROL.search(value) or _contains_surrogate(value):
        raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
    trimmed = value.strip()
    if not trimmed:
        raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
    if _CONTROL_OR_WS.search(trimmed):
        raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
    try:
        parts = urlsplit(trimmed)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
        if parts.username is not None or parts.password is not None:
            raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
        hostname = parts.hostname
        if not hostname or hostname.strip(".") == "":
            raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
        if parts.netloc.endswith(":"):
            raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
        port = parts.port
    except ValueError:
        raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID") from None
    if port is not None and not (1 <= port <= 65535):
        raise UserConfirmationValidationError("USER_CONFIRMATION_URL_INVALID")
    return trimmed


def _validate_confirmation_text(value: object) -> str:
    if not isinstance(value, str) or len(value) > _MAX_TEXT_LENGTH:
        raise UserConfirmationValidationError("USER_CONFIRMATION_TEXT_INVALID")
    if _CONTROL.search(value) or _contains_surrogate(value):
        raise UserConfirmationValidationError("USER_CONFIRMATION_TEXT_INVALID")
    trimmed = value.strip()
    if not trimmed:
        raise UserConfirmationValidationError("USER_CONFIRMATION_TEXT_INVALID")
    return trimmed


def _validate_reference_number(value: object) -> str:
    if not isinstance(value, str) or len(value) > _MAX_REFERENCE_LENGTH:
        raise UserConfirmationValidationError("USER_CONFIRMATION_REFERENCE_INVALID")
    if _CONTROL.search(value) or _contains_surrogate(value):
        raise UserConfirmationValidationError("USER_CONFIRMATION_REFERENCE_INVALID")
    trimmed = value.strip()
    if not trimmed:
        raise UserConfirmationValidationError("USER_CONFIRMATION_REFERENCE_INVALID")
    return trimmed


def _application_row(connection, profile_id: str, application_id: str, *, lock: bool = False) -> dict:
    query = select(m.applications.c.id, m.applications.c.state).where(
        m.applications.c.id == application_id,
        m.applications.c.profile_id == profile_id,
    )
    if lock:
        query = query.with_for_update()
    row = connection.execute(query).mappings().one_or_none()
    if row is None:
        raise NoResultFound("APPLICATION_NOT_FOUND")
    return dict(row)


def _compare_fields(stored: dict, expected: dict) -> bool:
    return all(
        stored.get(key) == expected.get(key)
        for key in (
            "profile_id",
            "application_id",
            "request_id",
            "confirmed_at",
            "confirmation_url",
            "confirmation_text",
            "reference_number",
        )
    )


def _format_record(event_id: str, payload: dict, *, replayed: bool) -> dict:
    return {
        "confirmation_id": event_id,
        "profile_id": payload["profile_id"],
        "application_id": payload["application_id"],
        "request_id": payload["request_id"],
        "attribution": ATTRIBUTION,
        "source": SOURCE,
        "detected": False,
        "provider_receipt_verified": False,
        "confirmed_at": payload["confirmed_at"],
        "confirmation_url": payload["confirmation_url"],
        "confirmation_text": payload["confirmation_text"],
        "reference_number": payload["reference_number"],
        "recorded_at": payload["recorded_at"],
        "replayed": replayed,
    }


def _validate_stored_payload(
    event_id: str,
    payload: object,
    profile_id: str,
    application_id: str,
    *,
    replayed: bool,
) -> dict:
    if not isinstance(payload, dict):
        raise UserConfirmationConflict("USER_CONFIRMATION_RECORD_INVALID")
    if (
        payload.get("schema_version") != 1
        or payload.get("confirmation_id") != event_id
        or payload.get("profile_id") != profile_id
        or payload.get("application_id") != application_id
        or payload.get("attribution") != ATTRIBUTION
        or payload.get("source") != SOURCE
        or payload.get("detected") is not False
        or payload.get("provider_receipt_verified") is not False
    ):
        raise UserConfirmationConflict("USER_CONFIRMATION_RECORD_INVALID")
    try:
        _validate_request_id(payload.get("request_id"))
        _validate_confirmed_at(payload.get("confirmed_at"))
        _validate_confirmation_url(payload.get("confirmation_url"))
        _validate_confirmation_text(payload.get("confirmation_text"))
        _validate_reference_number(payload.get("reference_number"))
        _validate_confirmed_at(payload.get("recorded_at"))
    except UserConfirmationValidationError:
        raise UserConfirmationConflict("USER_CONFIRMATION_RECORD_INVALID") from None
    return _format_record(event_id, payload, replayed=replayed)


def record_user_confirmation(
    store,
    profile_id: str,
    application_id: str,
    *,
    request_id: object,
    confirmed_at: object,
    confirmation_url: object,
    confirmation_text: object,
    reference_number: object,
) -> dict:
    """Persist an explicit user-reported confirmation receipt.

    Never modifies ``applications.state`` or ``applications.confirmation`` and
    never marks the confirmation as detected or provider-verified.
    """
    valid_request_id = _validate_request_id(request_id)
    valid_confirmed_at = _validate_confirmed_at(confirmed_at)
    valid_url = _validate_confirmation_url(confirmation_url)
    valid_text = _validate_confirmation_text(confirmation_text)
    valid_reference = _validate_reference_number(reference_number)

    event_id = identity("user-confirmation-v1", application_id, valid_request_id)
    expected = {
        "profile_id": profile_id,
        "application_id": application_id,
        "request_id": valid_request_id,
        "confirmed_at": valid_confirmed_at,
        "confirmation_url": valid_url,
        "confirmation_text": valid_text,
        "reference_number": valid_reference,
    }

    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = _application_row(connection, profile_id, application_id, lock=True)
        existing = connection.execute(
            select(m.audit.c.payload).where(
                m.audit.c.id == event_id,
                m.audit.c.entity_id == application_id,
                m.audit.c.action == ACTION,
            )
        ).scalar_one_or_none()
        if existing is not None:
            if not isinstance(existing, dict) or not _compare_fields(existing, expected):
                raise UserConfirmationConflict("USER_CONFIRMATION_REQUEST_CONFLICT")
            return _validate_stored_payload(event_id, existing, profile_id, application_id, replayed=True)
        if application["state"] not in ELIGIBLE_STATES:
            raise UserConfirmationConflict("USER_CONFIRMATION_STATE_NOT_ELIGIBLE")

        timestamp = now()
        payload = {
            "schema_version": 1,
            "confirmation_id": event_id,
            **expected,
            "attribution": ATTRIBUTION,
            "source": SOURCE,
            "detected": False,
            "provider_receipt_verified": False,
            "recorded_at": timestamp,
        }
        connection.execute(
            m.audit.insert().values(
                id=event_id,
                entity_id=application_id,
                action=ACTION,
                timestamp=timestamp,
                payload=payload,
            )
        )
    return _format_record(event_id, payload, replayed=False)


def latest_user_confirmation(store, profile_id: str, application_id: str) -> dict | None:
    """Return the most recent user-reported confirmation for an application."""
    with store.engine.connect() as connection:
        _application_row(connection, profile_id, application_id)
        row = connection.execute(
            select(m.audit.c.id, m.audit.c.payload)
            .where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == ACTION,
            )
            .order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())
            .limit(1)
        ).mappings().one_or_none()
        if row is None:
            return None
        return _validate_stored_payload(row["id"], row["payload"], profile_id, application_id, replayed=False)
