"""Append-only, compare-first Google Sheets tracker sync plan and execution.

The service never edits or deletes existing external rows. Execution only accepts
an append-only transport after explicit confirmation of a server-computed plan
digest; MJobs remains the source of truth for every appended cell.
"""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DBAPIError, NoResultFound

from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.sheets_tracker_preview import (
    SheetsTrackerPreviewError,
    build_sheets_tracker_preview,
)


DEFAULT_SHEET_NAME = "Sheet1"
MAX_SPREADSHEET_ID_CHARS = 128
MAX_SHEET_NAME_CHARS = 128
_SPREADSHEET_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class SheetsTrackerSyncError(ValueError):
    """A Sheets sync request or operation failed closed with a fixed code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _require_profile(store, profile_id) -> None:
    if not isinstance(profile_id, str) or not profile_id or len(profile_id) > 128:
        raise SheetsTrackerSyncError("PROFILE_NOT_FOUND")
    try:
        store.profile(profile_id)
    except NoResultFound:
        raise SheetsTrackerSyncError("PROFILE_NOT_FOUND") from None


def _target_dict(profile_id: str, row) -> dict:
    if row is None:
        return {
            "profile_id": profile_id,
            "configured": False,
            "enabled": False,
            "spreadsheet_id": None,
            "sheet_name": None,
            "updated_at": None,
        }
    return {
        "profile_id": profile_id,
        "configured": True,
        "enabled": bool(row["enabled"]),
        "spreadsheet_id": row["spreadsheet_id"],
        "sheet_name": row["sheet_name"],
        "updated_at": row["updated_at"],
    }


def read_sheets_tracker_target(store, profile_id: str) -> dict:
    """Return durable non-secret target settings; default is unconfigured/disabled."""
    _require_profile(store, profile_id)
    with store.engine.connect() as connection:
        row = connection.execute(select(m.sheets_tracker_targets).where(
            m.sheets_tracker_targets.c.profile_id == profile_id,
        )).mappings().one_or_none()
    return _target_dict(profile_id, row)


def _validate_target_settings(settings) -> dict:
    if not isinstance(settings, dict) or set(settings) != {
            "enabled", "spreadsheet_id", "sheet_name"}:
        raise SheetsTrackerSyncError("INVALID_TARGET")
    enabled = settings["enabled"]
    spreadsheet_id = settings["spreadsheet_id"]
    sheet_name = settings["sheet_name"]
    if type(enabled) is not bool:
        raise SheetsTrackerSyncError("INVALID_TARGET")
    if (not isinstance(spreadsheet_id, str)
            or not _SPREADSHEET_ID.fullmatch(spreadsheet_id)):
        raise SheetsTrackerSyncError("INVALID_TARGET")
    if not isinstance(sheet_name, str):
        raise SheetsTrackerSyncError("INVALID_TARGET")
    sheet_name = sheet_name.strip()
    if (not 1 <= len(sheet_name) <= MAX_SHEET_NAME_CHARS
            or any(ord(character) < 32 or ord(character) == 127
                   for character in sheet_name)):
        raise SheetsTrackerSyncError("INVALID_TARGET")
    return {
        "enabled": enabled,
        "spreadsheet_id": spreadsheet_id,
        "sheet_name": sheet_name,
    }


def save_sheets_tracker_target(store, profile_id: str, settings) -> dict:
    """Persist strict non-secret target settings locally; performs no network I/O."""
    _require_profile(store, profile_id)
    validated = _validate_target_settings(settings)
    timestamp = now()
    with store.engine.begin() as connection:
        upsert(
            connection,
            m.sheets_tracker_targets,
            {
                "id": identity("sheets-tracker-target", profile_id),
                "profile_id": profile_id,
                "enabled": validated["enabled"],
                "spreadsheet_id": validated["spreadsheet_id"],
                "sheet_name": validated["sheet_name"],
                "updated_at": timestamp,
            },
            replace=True,
        )
    return read_sheets_tracker_target(store, profile_id)


def _enabled_target(store, profile_id: str) -> dict:
    target = read_sheets_tracker_target(store, profile_id)
    if not target["configured"] or not target["enabled"]:
        raise SheetsTrackerSyncError("TARGET_DISABLED")
    return target


def _plan_from_preview(preview: dict, *, profile_id: str | None, target: dict) -> dict:
    proposed_rows = preview["proposed_rows"]
    default_headers = preview["default_headers"]
    will_append_header_row = bool(default_headers) and bool(proposed_rows)
    decisions = preview["decisions"]
    held_rows = [
        decision for decision in decisions if decision["decision"] == "HELD"
    ]
    matched_count = sum(
        1 for decision in decisions if decision["decision"] == "MATCHED"
    )
    suppressed_count = sum(
        1 for decision in decisions if decision["decision"] == "SUPPRESSED"
    )
    digest_payload = {
        "profile_id": profile_id,
        "target": {
            "spreadsheet_id": target["spreadsheet_id"],
            "sheet_name": target["sheet_name"],
        },
        "header_mapping": preview["header_mapping"],
        "ambiguous_header_fields": preview["ambiguous_header_fields"],
        "default_headers": default_headers,
        "will_append_header_row": will_append_header_row,
        "existing_row_count": preview["existing_row_count"],
        "proposed_rows": proposed_rows,
    }
    plan_sha256 = hashlib.sha256(
        json.dumps(
            digest_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()
    return {
        "profile_id": profile_id,
        "target": {
            "configured": bool(target.get("configured", True)),
            "enabled": bool(target.get("enabled", True)),
            "spreadsheet_id": target["spreadsheet_id"],
            "sheet_name": target["sheet_name"],
        },
        "preview_only": True,
        "append_only": True,
        "plan_sha256": plan_sha256,
        "header_mapping": preview["header_mapping"],
        "ambiguous_header_fields": preview["ambiguous_header_fields"],
        "default_headers": default_headers,
        "preserved_header_count": preview["preserved_header_count"],
        "existing_row_count": preview["existing_row_count"],
        "proposed_rows": proposed_rows,
        "proposed_row_count": len(proposed_rows),
        "will_append_header_row": will_append_header_row,
        "rows_to_append_count": len(proposed_rows) + (1 if will_append_header_row else 0),
        "decisions": decisions,
        "held_rows": held_rows,
        "matched_count": matched_count,
        "suppressed_count": suppressed_count,
    }


def build_sheets_tracker_sync_plan(
    applications,
    headers,
    rows,
    *,
    cell_sanitizer=None,
    profile_id: str | None = None,
    target: dict | None = None,
) -> dict:
    """Pure compare-first plan builder over caller-supplied applications and snapshot."""
    if cell_sanitizer is None:
        from services.data_export import _csv_cell as cell_sanitizer
    if target is None:
        target = {"configured": True, "enabled": True,
                  "spreadsheet_id": "", "sheet_name": ""}
    try:
        preview = build_sheets_tracker_preview(
            headers, rows, applications, cell_sanitizer=cell_sanitizer,
        )
    except SheetsTrackerPreviewError as error:
        raise SheetsTrackerSyncError(error.code) from None
    return _plan_from_preview(preview, profile_id=profile_id, target=target)


def _preview_for_profile(store, profile_id: str, headers, rows) -> dict:
    from services.data_export import DataExportError, preview_sheets_tracker

    try:
        return preview_sheets_tracker(store, profile_id, headers, rows)
    except SheetsTrackerPreviewError as error:
        raise SheetsTrackerSyncError(error.code) from None
    except DataExportError as error:
        if error.code == "PROFILE_NOT_FOUND":
            raise SheetsTrackerSyncError("PROFILE_NOT_FOUND") from None
        if error.code == "EXPORT_TOO_LARGE":
            raise SheetsTrackerSyncError("PREVIEW_TOO_LARGE") from None
        raise SheetsTrackerSyncError("PREVIEW_INVALID_SNAPSHOT") from None


def plan_sheets_tracker_sync(store, profile_id: str, headers, rows) -> dict:
    """Compare caller-provided sheet rows with this profile's MJobs applications.

    The plan is offline: it never creates a transport or performs network I/O.
    """
    _require_profile(store, profile_id)
    target = _enabled_target(store, profile_id)
    preview = _preview_for_profile(store, profile_id, headers, rows)
    return _plan_from_preview(preview, profile_id=profile_id, target=target)


def _validate_transport(transport) -> None:
    if transport is None:
        raise SheetsTrackerSyncError("TRANSPORT_UNAVAILABLE")
    if getattr(transport, "append_only", False) is not True:
        raise SheetsTrackerSyncError("TRANSPORT_NOT_APPEND_ONLY")
    if (not callable(getattr(transport, "read_snapshot", None))
            or not callable(getattr(transport, "append_rows", None))):
        raise SheetsTrackerSyncError("TRANSPORT_UNAVAILABLE")


def _rows_to_append(preview: dict, plan: dict) -> list[list[str]]:
    rows = []
    if plan["will_append_header_row"] and preview["default_headers"] is not None:
        rows.append(list(preview["default_headers"]))
    for proposed in plan["proposed_rows"]:
        rows.append(list(proposed["cells"]))
    return rows


def _lock_sync_target(connection, profile_id: str):
    """Lock the profile target and its shared sheet across API deployments."""
    try:
        if connection.dialect.name == "sqlite":
            # SQLite ignores SELECT FOR UPDATE. Its Store connection timeout is
            # bounded, and this narrower busy timeout also covers BEGIN IMMEDIATE.
            connection.exec_driver_sql("PRAGMA busy_timeout=5000")
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif connection.dialect.name == "postgresql":
            # A competing confirmation must not wait indefinitely for a caller
            # holding the row lock during the remote compare/append operation.
            connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        row = connection.execute(
            select(m.sheets_tracker_targets).where(
                m.sheets_tracker_targets.c.profile_id == profile_id,
            ).with_for_update()
        ).mappings().one_or_none()
    except DBAPIError as error:
        original = error.orig
        sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        message = str(original).lower()
        lock_conflict = (
            sqlstate == "55P03"
            or (connection.dialect.name == "sqlite" and "locked" in message)
        )
        if lock_conflict:
            raise SheetsTrackerSyncError("SYNC_BUSY") from None
        raise
    if row is None or not row["enabled"]:
        raise SheetsTrackerSyncError("TARGET_DISABLED")
    resource_key = hashlib.sha256(
        f'{row["spreadsheet_id"]}\0{row["sheet_name"]}'.encode("utf-8")
    ).hexdigest()
    lock_table = m.sheets_tracker_sync_locks
    insert = pg_insert if connection.dialect.name == "postgresql" else sqlite_insert
    connection.execute(
        insert(lock_table).values(
            id=resource_key, resource_key=resource_key,
        ).on_conflict_do_nothing(
            index_elements=[lock_table.c.resource_key],
        )
    )
    connection.execute(
        select(lock_table.c.resource_key)
        .where(lock_table.c.resource_key == resource_key)
        .with_for_update()
    ).one()
    return row


def execute_sheets_tracker_sync(
    store,
    profile_id: str,
    transport,
    *,
    confirmed,
    expected_plan_sha256,
) -> dict:
    """Append only the confirmed plan's new rows through an append-only transport.

    No transport call happens before profile, confirmation, plan digest, target,
    and append-only transport validation. Existing external rows are never edited
    or deleted; only new header (on an empty sheet) and data rows are appended.
    """
    _require_profile(store, profile_id)
    if confirmed is not True:
        raise SheetsTrackerSyncError("CONFIRMATION_REQUIRED")
    if (not isinstance(expected_plan_sha256, str)
            or len(expected_plan_sha256) != 64
            or any(character not in "0123456789abcdef"
                   for character in expected_plan_sha256)):
        raise SheetsTrackerSyncError("PLAN_REQUIRED")
    _enabled_target(store, profile_id)
    _validate_transport(transport)
    appended_count = 0
    header_appended = False
    append_attempted = False
    # Hold a database target lock through read/compare/append. This serializes
    # simultaneous confirmations across threads and API processes sharing the
    # database; the second caller then re-reads and receives PLAN_STALE.
    with store.engine.connect() as connection:
        transaction = None
        try:
            if connection.dialect.name != "sqlite":
                transaction = connection.begin()
            locked_target = _lock_sync_target(connection, profile_id)
            target = _target_dict(profile_id, locked_target)
            try:
                snapshot = transport.read_snapshot()
            except Exception:
                raise SheetsTrackerSyncError("TRANSPORT_READ_FAILED") from None
            if (not isinstance(snapshot, dict)
                    or not isinstance(snapshot.get("headers"), list)
                    or not isinstance(snapshot.get("rows"), list)):
                raise SheetsTrackerSyncError("TRANSPORT_SNAPSHOT_INVALID")

            preview = _preview_for_profile(
                store, profile_id, snapshot["headers"], snapshot["rows"],
            )
            plan = _plan_from_preview(preview, profile_id=profile_id, target=target)
            if plan["plan_sha256"] != expected_plan_sha256:
                raise SheetsTrackerSyncError("PLAN_STALE")

            rows_to_append = _rows_to_append(preview, plan)
            if rows_to_append:
                append_attempted = True
                try:
                    result = transport.append_rows(rows_to_append)
                except Exception:
                    raise SheetsTrackerSyncError("TRANSPORT_APPEND_FAILED") from None
                if (not isinstance(result, dict)
                        or type(result.get("appended_row_count")) is not int
                        or result["appended_row_count"] != len(rows_to_append)):
                    raise SheetsTrackerSyncError("TRANSPORT_APPEND_UNCONFIRMED")
                appended_count = result["appended_row_count"]
                header_appended = bool(plan["will_append_header_row"])
            try:
                if transaction is not None:
                    transaction.commit()
                else:
                    connection.commit()
            except Exception:
                # The sheet may already have accepted the append. Return the
                # explicit unknown-outcome code so callers inspect before retry.
                raise SheetsTrackerSyncError(
                    "TRANSPORT_APPEND_UNCONFIRMED" if append_attempted
                    else "SYNC_COMMIT_FAILED"
                ) from None
        except Exception:
            if transaction is not None:
                try:
                    transaction.rollback()
                except Exception:
                    pass
            else:
                try:
                    connection.rollback()
                except Exception:
                    pass
            raise

    return {
        "mode": "APPEND_ONLY",
        "profile_id": profile_id,
        "confirmed": True,
        "plan_sha256": expected_plan_sha256,
        "target": {
            "spreadsheet_id": target["spreadsheet_id"],
            "sheet_name": target["sheet_name"],
        },
        "appended_row_count": appended_count,
        "header_row_appended": header_appended,
        "new_application_count": plan["proposed_row_count"],
        "existing_row_count": plan["existing_row_count"],
        "held_count": len(plan["held_rows"]),
        "external_rows_modified": 0,
        "external_rows_deleted": 0,
        "mjobs_source_of_truth": True,
        "already_in_sync": appended_count == 0,
        "recorded_at": now(),
    }
