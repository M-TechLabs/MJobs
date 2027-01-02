"""Deterministic profile-scoped CSV, JSON, and safe backup exports."""
from __future__ import annotations

import base64
import csv
from datetime import date, datetime
import hashlib
import io
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

from sqlalchemy import case, func, select, union

from packages.domain.filesystem_bounds import (
    FilesystemOperationTimeout,
    bounded_filesystem_call,
)
from packages.persistence import models as m
from packages.persistence import resume_workspace as _resume_workspace  # registers its table
from packages.persistence.store import identity
from services.applications.user_confirmation import REPORT_LABEL, active_report_ids
from packages.persistence.resume_outcomes import (
    bindings as resume_outcome_bindings,
    events as resume_outcome_events,
)
from packages.persistence.recovery_history import SAFE_DISCOVERY_REASON_CODES, read_recovery_history
from services.tracking.applications import (
    EXTERNAL_REPORT_SOURCES,
    PIPELINE_STATUSES,
    TRACKING_ATTRIBUTIONS,
    TRACKING_EVIDENCE_ACTIONS,
)


MAX_EXPORT_ROWS = 10_000
MAX_EXPORT_BYTES = 5 * 1024 * 1024
FILESYSTEM_TIMEOUT_SECONDS = 10.0

_JOB_COLUMNS = (
    "id", "company", "requisition", "title", "description", "skills", "location",
    "remote_type", "application_url", "match_score", "application_state",
)
_APPLICATION_COLUMNS = (
    "id", "job_id", "title", "company", "state", "target", "provider",
    "application_url", "created_at", "submitted_at", "receipt_attribution",
)
_EXCLUDED_KEY_PARTS = (
    "password", "credential", "secret", "token", "cookie", "browser", "session",
    "raw", "diagnostic", "trace", "confirmation", "steps", "generationcontext",
    "apikey", "accesskey", "privatekey", "signingkey", "encryptionkey",
)
_EXCLUDED_KEYS = frozenset({
    "authorization", "proxyauthorization", "auth", "authheader", "bearer",
    "authentication", "authenticationheader", "authorizationheader", "httpauthorization",
})
_NON_ALPHANUMERIC = re.compile(r"[^a-z0-9]+")


class DataExportError(ValueError):
    """A bounded, profile-scoped export cannot be produced safely."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _profile(connection, profile_id):
    if not isinstance(profile_id, str) or not profile_id or len(profile_id) > 128:
        raise DataExportError("PROFILE_NOT_FOUND")
    row = connection.execute(select(
        m.profiles.c.id, m.profiles.c.name, m.profiles.c.email, m.profiles.c.version,
    ).where(m.profiles.c.id == profile_id)).mappings().one_or_none()
    if row is None:
        raise DataExportError("PROFILE_NOT_FOUND")
    return dict(row)


def _safe_json_value(value):
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        safe = {}
        for key, item in value.items():
            key_text = str(key)
            compact_key = _NON_ALPHANUMERIC.sub("", key_text.casefold())
            if (compact_key in _EXCLUDED_KEYS
                    or any(part in compact_key for part in _EXCLUDED_KEY_PARTS)):
                continue
            safe[key_text] = _safe_json_value(item)
        return safe
    if isinstance(value, (list, tuple)):
        return [_safe_json_value(item) for item in value]
    # Binary blobs and arbitrary objects are never serialized into user exports.
    return None


def _json_text(value) -> str:
    try:
        encoded = json.dumps(
            _safe_json_value(value), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
    except (RecursionError, TypeError, ValueError):
        raise DataExportError("EXPORT_INVALID_DATA") from None
    if len(encoded.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise DataExportError("EXPORT_TOO_LARGE")
    return encoded


def _safe_url(value):
    if not isinstance(value, str) or len(value) > 4096:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme.casefold() not in {"http", "https"}
                or not parsed.hostname or parsed.username is not None or parsed.password is not None):
            return None
        # A capability in the path is as private as a query token. Omit the
        # entire link rather than exporting a secret or a misleading partial URL.
        # Decode before splitting so encoded separators cannot hide a marker.
        sensitive_segments = {"token", "session", "auth", "password", "secret",
                              "credential", "access_key"}
        if any(segment.casefold() in sensitive_segments
               for segment in unquote(parsed.path).split("/")):
            return None
        # Query strings and fragments can carry access tokens or session state.
        host = parsed.hostname.casefold()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme.casefold(), host, parsed.path, "", ""))
    except ValueError:
        return None


def _bounded_rows(connection, table, profile_id, columns, *, order_by=None):
    selected = [table.c[name] for name in columns]
    statement = select(*selected).where(table.c.profile_id == profile_id)
    statement = statement.order_by(*(order_by or (table.c.id,))).limit(MAX_EXPORT_ROWS + 1)
    return _collect_rows(connection, statement)


def _collect_rows(connection, statement):
    rows = []
    total_bytes = 2
    try:
        for row in connection.execute(statement).mappings():
            if len(rows) >= MAX_EXPORT_ROWS:
                raise DataExportError("EXPORT_TOO_LARGE")
            safe = _safe_json_value(dict(row))
            encoded = json.dumps(safe, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"), allow_nan=False)
            total_bytes += len(encoded.encode("utf-8")) + 1
            if total_bytes > MAX_EXPORT_BYTES:
                raise DataExportError("EXPORT_TOO_LARGE")
            rows.append(safe)
    except (RecursionError, TypeError, ValueError) as error:
        if isinstance(error, DataExportError):
            raise
        raise DataExportError("EXPORT_INVALID_DATA") from None
    return rows


def _profile_job_ids(profile_id):
    return union(
        select(m.matches.c.job_id).where(m.matches.c.profile_id == profile_id),
        select(m.applications.c.job_id).where(m.applications.c.profile_id == profile_id),
    ).subquery("profile_export_job_ids")


def export_source_metadata_json(store, profile_id):
    """Export bounded posting projections for only this profile's associated jobs.

    This separate contract does not change profile backup/restore. It exports only
    the bounded projection and never promotes metadata into confidence or authority.
"""
    from services.normalization.source_metadata import source_metadata_view

    with store.read_snapshot() as connection:
        _profile(connection, profile_id)
        profile_jobs = _profile_job_ids(profile_id)
        statement = (
            select(m.postings)
            .join(profile_jobs, profile_jobs.c.job_id == m.postings.c.job_id)
            .order_by(m.postings.c.job_id, m.postings.c.id)
            .limit(MAX_EXPORT_ROWS + 1)
            .execution_options(stream_results=True, yield_per=1, max_row_buffer=1)
        )
        postings = []
        total_bytes = 256 + len(profile_id.encode("utf-8"))
        with connection.execute(statement) as result:
            for posting in result.mappings():
                if len(postings) >= MAX_EXPORT_ROWS:
                    raise DataExportError("EXPORT_TOO_LARGE")
                row = {
                    "job_id": posting["job_id"],
                    "source_metadata": source_metadata_view(dict(posting)),
                }
                encoded = json.dumps(row, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                total_bytes += len(encoded.encode("utf-8")) + 1
                if total_bytes > MAX_EXPORT_BYTES:
                    raise DataExportError("EXPORT_TOO_LARGE")
                postings.append(row)
        document = {
            "schema_version": 1,
            "export_type": "source_metadata",
            "profile_id": profile_id,
            "postings": postings,
        }
        serialized = json.dumps(document, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(serialized.encode("utf-8")) > MAX_EXPORT_BYTES:
            raise DataExportError("EXPORT_TOO_LARGE")
        return serialized


def _safe_discovery_reasons(value):
    if not isinstance(value, list):
        return [], False
    safe = [item for item in value if isinstance(item, str) and item in SAFE_DISCOVERY_REASON_CODES]
    return safe, len(safe) == len(value)


def _discovery_history(connection, profile_id, jobs, route_rows):
    """Return allowlisted inert snapshots plus previously recovered history."""
    job_ids = {row["id"] for row in jobs}
    company_ids = {row["company_id"] for row in route_rows}
    rows = {}
    requests = _bounded_rows(
        connection, m.company_discovery_requests, profile_id,
        ("id", "company_id", "company_source_id", "candidate_id", "trigger_job_id",
         "profile_id", "reasons", "highest_match_score", "created_at", "last_seen_at",
         "state", "revision", "selected_website"),
    )
    for request in requests:
        source_id = request["id"]
        trigger = request["trigger_job_id"]
        company = request["company_id"]
        safe_reasons, reasons_complete = _safe_discovery_reasons(request["reasons"])
        payload = {
            "historical_refs": {key: request[key] for key in (
                "profile_id", "company_id", "company_source_id", "candidate_id", "trigger_job_id",
            ) if request.get(key) is not None},
            "target_job_id": trigger if trigger in job_ids else None,
            "target_company_id": company if company in company_ids else None,
            "state": request["state"] if request["state"] in {
                "NEEDS_ORIGIN_REVIEW", "QUEUED", "DISMISSED",
            } else "UNKNOWN",
            "reasons": safe_reasons,
            "highest_match_score": request["highest_match_score"],
            "created_at": request["created_at"], "last_seen_at": request["last_seen_at"],
            "revision": request["revision"], "selected_website": _safe_url(request["selected_website"]),
            "reference_status": "LINKED" if trigger in job_ids else "JOB_NOT_IN_BACKUP",
            "metadata_status": ("COMPLETE" if reasons_complete and all(request.get(key) for key in (
                "company_id", "company_source_id", "candidate_id", "trigger_job_id",
            )) else "PARTIAL"),
            "authorization_required": True,
        }
        rows[source_id] = {"kind": "company_discovery_request", "source_identity": source_id,
                           "schema_version": 1, "payload": payload,
                           "created_at": request["created_at"]}
    for item in read_recovery_history(connection, profile_id):
        # The archive contains a fixed allowlisted payload; export retains the
        # same stable source identity and remapped target references.
        current = rows.get(item["source_identity"])
        if current is not None and current != {key: item[key] for key in current}:
            raise DataExportError("EXPORT_INVALID_DATA")
        rows[item["source_identity"]] = item
    return [rows[key] for key in sorted(rows)]


def _jobs(connection, profile, profile_id):
    profile_job_ids = _profile_job_ids(profile_id)
    route_choice = select(
        m.routes.c.job_id, func.min(m.routes.c.id).label("route_id"),
    ).group_by(m.routes.c.job_id).subquery("profile_export_routes")
    route_id = case(
        (m.applications.c.route_id.is_not(None), m.applications.c.route_id),
        else_=route_choice.c.route_id,
    )
    primary_application_id = (
        select(m.applications.c.id)
        .where(
            m.applications.c.job_id == m.jobs.c.id,
            m.applications.c.profile_id == profile_id,
        )
        .order_by(m.applications.c.created_at, m.applications.c.id)
        .limit(1)
        .correlate(m.jobs)
        .scalar_subquery()
    )
    statement = select(
        m.jobs.c.id, m.companies.c.name.label("company"), m.jobs.c.requisition,
        m.jobs.c.title, m.jobs.c.description, m.jobs.c.skills, m.jobs.c.location,
        m.jobs.c.remote_type, m.routes.c.url.label("application_url"),
        m.matches.c.score.label("match_score"),
        m.applications.c.state.label("application_state"),
    ).select_from(
        m.jobs.join(profile_job_ids, profile_job_ids.c.job_id == m.jobs.c.id)
        .join(m.companies, m.companies.c.id == m.jobs.c.company_id)
        .outerjoin(m.matches, (m.matches.c.job_id == m.jobs.c.id)
                   & (m.matches.c.profile_id == profile_id)
                   & (m.matches.c.profile_version == profile["version"]))
        .outerjoin(m.applications, m.applications.c.id == primary_application_id)
        .outerjoin(route_choice, route_choice.c.job_id == m.jobs.c.id)
        .outerjoin(m.routes, m.routes.c.id == route_id)
    ).order_by(m.jobs.c.title, m.companies.c.name, m.jobs.c.id).limit(MAX_EXPORT_ROWS + 1)
    rows = _collect_rows(connection, statement)
    for row in rows:
        row["application_url"] = _safe_url(row.get("application_url"))
        row["skills"] = _safe_json_value(row.get("skills"))
    return rows


def _applications(connection, profile_id):
    statement = select(
        m.applications.c.id, m.applications.c.job_id, m.jobs.c.title,
        m.companies.c.name.label("company"), m.applications.c.state,
        m.applications.c.target, m.routes.c.provider,
        m.routes.c.url.label("application_url"), m.applications.c.created_at,
        m.applications.c.submitted_at,
    ).select_from(
        m.applications.join(m.jobs, m.jobs.c.id == m.applications.c.job_id)
        .join(m.companies, m.companies.c.id == m.jobs.c.company_id)
        .join(m.routes, m.routes.c.id == m.applications.c.route_id)
    ).where(m.applications.c.profile_id == profile_id).order_by(
        m.applications.c.created_at, m.applications.c.id,
    ).limit(MAX_EXPORT_ROWS + 1)
    rows = _collect_rows(connection, statement)
    reported = active_report_ids(connection, profile_id, (row["id"] for row in rows))
    for row in rows:
        row["application_url"] = _safe_url(row.get("application_url"))
        if row["id"] in reported:
            row["receipt_attribution"] = REPORT_LABEL
    return rows


def _csv_cell(value):
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(_safe_json_value(value), ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"), allow_nan=False)
    elif value is None:
        value = ""
    elif isinstance(value, (date, datetime)):
        value = value.isoformat()
    elif not isinstance(value, str):
        value = str(value)
    # Prevent spreadsheet formula execution while preserving the source text.
    if value.lstrip().startswith(("=", "+", "-", "@")):
        value = "'" + value
    return value


def _csv(rows, columns):
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(_csv_cell(row.get(column)) for column in columns)
    result = output.getvalue()
    if len(result.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise DataExportError("EXPORT_TOO_LARGE")
    return result


def _application_tracking(connection, profile_id, applications):
    """Export bounded, sanitized durable tracking evidence for this profile."""
    application_ids = {row["id"] for row in applications}
    if not application_ids:
        return []
    entities = {
        identity("application-tracking", profile_id, application_id): application_id
        for application_id in sorted(application_ids)
    }
    collected = []
    entity_ids = list(entities)
    for offset in range(0, len(entity_ids), 900):
        batch = entity_ids[offset:offset + 900]
        statement = select(
            m.audit.c.id, m.audit.c.entity_id, m.audit.c.action,
            m.audit.c.payload, m.audit.c.timestamp,
        ).where(
            m.audit.c.entity_id.in_(batch),
            m.audit.c.action.in_(TRACKING_EVIDENCE_ACTIONS),
        ).order_by(m.audit.c.id).limit(MAX_EXPORT_ROWS + 1 - len(collected))
        for row in connection.execute(statement).mappings():
            if len(collected) >= MAX_EXPORT_ROWS:
                raise DataExportError("EXPORT_TOO_LARGE")
            event_id = row["id"]
            action = row["action"]
            timestamp = row["timestamp"]
            if (not isinstance(event_id, str) or not event_id or len(event_id) > 128
                    or not isinstance(timestamp, str) or not timestamp or len(timestamp) > 64):
                raise DataExportError("EXPORT_INVALID_DATA")
            payload = row["payload"]
            if not isinstance(payload, dict):
                raise DataExportError("EXPORT_INVALID_DATA")
            sequence = payload.get("sequence", 0)
            if type(sequence) is not int or not 0 <= sequence <= 1_000_000:
                raise DataExportError("EXPORT_INVALID_DATA")
            event = {
                "id": event_id,
                "application_id": entities[row["entity_id"]],
                "action": action,
                "sequence": sequence,
                "timestamp": timestamp,
            }
            if action == "APPLICATION_PIPELINE_STATUS":
                status = payload.get("status")
                if status is not None and (
                        not isinstance(status, str) or status not in PIPELINE_STATUSES):
                    raise DataExportError("EXPORT_INVALID_DATA")
                attribution = payload.get("attribution")
                if attribution is not None and (
                        not isinstance(attribution, str)
                        or attribution not in TRACKING_ATTRIBUTIONS):
                    raise DataExportError("EXPORT_INVALID_DATA")
                event["status"] = status
                event["attribution"] = attribution
            elif action == "EXTERNAL_APPLICATION_REPORTED":
                source = payload.get("source")
                applied_at = payload.get("applied_at")
                if (not isinstance(source, str)
                        or source not in EXTERNAL_REPORT_SOURCES
                        or not isinstance(applied_at, str) or not applied_at
                        or len(applied_at) > 64):
                    raise DataExportError("EXPORT_INVALID_DATA")
                raw_url = payload.get("application_url")
                event["source"] = source
                event["applied_at"] = applied_at
                event["application_url"] = (
                    _safe_url(raw_url) if raw_url is not None else None
                )
            else:
                raise DataExportError("EXPORT_INVALID_DATA")
            collected.append(event)
    collected.sort(key=lambda row: (
        row["application_id"], row["sequence"], row["timestamp"], row["id"],
    ))
    return collected


def export_jobs_csv(store, profile_id: str) -> str:
    """Export matched or applied jobs for exactly one existing profile."""
    with store.engine.connect() as connection:
        profile = _profile(connection, profile_id)
        return _csv(_jobs(connection, profile, profile_id), _JOB_COLUMNS)


def export_applications_csv(store, profile_id: str) -> str:
    """Export safe application status fields for exactly one existing profile."""
    with store.engine.connect() as connection:
        _profile(connection, profile_id)
        return _csv(_applications(connection, profile_id), _APPLICATION_COLUMNS)


def preview_sheets_tracker(store, profile_id: str, headers, rows) -> dict:
    """Compare a caller-provided sheet snapshot with this profile's bounded apps.

    This is a read-only preview. It never connects to a sheet or writes tracker data.
    """
    with store.engine.connect() as connection:
        _profile(connection, profile_id)
        applications = _applications(connection, profile_id)
    from services.sheets_tracker_preview import build_sheets_tracker_preview

    return build_sheets_tracker_preview(
        headers, rows, applications, cell_sanitizer=_csv_cell,
    )


def _profile_rows(connection, table, profile_id, columns):
    return _bounded_rows(connection, table, profile_id, columns)


def _confirmed_company_names(connection, profile_id):
    """This profile's exact company-name confirmations that are still current.

    The section name avoids "confirmation", which the export sanitizer drops as
    submission evidence.
    """
    table = m.company_name_confirmations
    return _collect_rows(connection, select(
        table.c.id, table.c.company_id, table.c.company_name, table.c.job_id,
        table.c.created_at,
    ).select_from(table.join(
        m.companies, (m.companies.c.id == table.c.company_id)
        & (m.companies.c.name == table.c.company_name),
    )).where(table.c.profile_id == profile_id)
        .order_by(table.c.id).limit(MAX_EXPORT_ROWS + 1))


def _document_file_records(store, connection, profile_id, output_dir):
    """Read only checksum-verified, profile-owned user-facing document files."""
    from services.documents.uploads import UploadStorageTimeout, read_resume

    deadline = time.monotonic() + FILESYSTEM_TIMEOUT_SECONDS

    def bounded(fn):
        try:
            return bounded_filesystem_call(
                fn, deadline=deadline, timeout_code="EXPORT_TIMEOUT",
            )
        except FilesystemOperationTimeout:
            raise DataExportError("EXPORT_TIMEOUT") from None

    def resolve_root():
        resolved = Path(output_dir).resolve()
        return resolved, resolved.is_symlink(), resolved.is_dir()

    root, root_symlink, root_is_dir = bounded(resolve_root)
    if root_symlink or not root_is_dir:
        raise DataExportError("EXPORT_FILE_UNAVAILABLE")
    records = []
    record_bytes = 2

    def append_record(record):
        nonlocal record_bytes
        record_bytes += len(_json_text(record).encode("utf-8")) + 1
        if record_bytes > MAX_EXPORT_BYTES:
            raise DataExportError("EXPORT_TOO_LARGE")
        records.append(record)

    with connection.execute(
        select(m.documents.c.id, m.documents.c.application_id, m.documents.c.files,
               m.documents.c.sha256)
        .join(m.applications, m.applications.c.id == m.documents.c.application_id)
        .where(m.applications.c.profile_id == profile_id)
        .order_by(m.documents.c.id)
        .limit(MAX_EXPORT_ROWS + 1)
    ).mappings() as documents:
        for document in documents:
            if len(records) >= MAX_EXPORT_ROWS:
                raise DataExportError("EXPORT_TOO_LARGE")
            app_root = root / document["application_id"]

            def validate_app_root():
                if app_root.is_symlink() or not app_root.resolve().is_relative_to(root):
                    raise DataExportError("EXPORT_FILE_UNAVAILABLE")

            bounded(validate_app_root)
            files = document["files"] if isinstance(document["files"], dict) else {}
            checksums = document["sha256"] if isinstance(document["sha256"], dict) else {}
            for file_format in ("docx", "pdf", "txt"):
                relative = files.get(file_format)
                expected = checksums.get(file_format)
                if relative is None:
                    continue
                if (not isinstance(relative, str) or not relative or len(relative) > 512
                        or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected)):
                    raise DataExportError("EXPORT_FILE_UNAVAILABLE")
                candidate = app_root / relative
                read_limit = min(MAX_EXPORT_BYTES, ((MAX_EXPORT_BYTES - record_bytes) // 4) * 3)

                def read_generated_file():
                    try:
                        resolved = candidate.resolve(strict=True)
                        if (not resolved.is_relative_to(app_root.resolve())
                                or candidate.is_symlink()
                                or not resolved.is_file()):
                            raise DataExportError("EXPORT_FILE_UNAVAILABLE")
                        size = resolved.stat().st_size
                        # Reserve room for base64 expansion and previously read files.
                        if size > read_limit:
                            raise DataExportError("EXPORT_TOO_LARGE")
                        with resolved.open("rb") as stream:
                            content = stream.read(read_limit + 1)
                        if len(content) > read_limit:
                            raise DataExportError("EXPORT_TOO_LARGE")
                        return content
                    except DataExportError:
                        raise
                    except (OSError, RuntimeError, ValueError):
                        raise DataExportError("EXPORT_FILE_UNAVAILABLE") from None

                content = bounded(read_generated_file)
                digest = hashlib.sha256(content).hexdigest()
                if digest.casefold() != expected.casefold():
                    raise DataExportError("EXPORT_FILE_UNAVAILABLE")
                append_record({"id": document["id"], "format": file_format,
                                "size_bytes": len(content), "sha256": digest,
                                "content_base64": base64.b64encode(content).decode("ascii")})

    with connection.execute(
        select(m.uploaded_resumes.c.id, m.uploaded_resumes.c.format,
               m.uploaded_resumes.c.size_bytes, m.uploaded_resumes.c.sha256)
        .where(m.uploaded_resumes.c.profile_id == profile_id)
        .order_by(m.uploaded_resumes.c.id).limit(MAX_EXPORT_ROWS + 1)
    ).mappings() as uploads:
        upload_count = 0
        for upload in uploads:
            if len(records) >= MAX_EXPORT_ROWS:
                raise DataExportError("EXPORT_TOO_LARGE")
            upload_count += 1
            if upload_count > MAX_EXPORT_ROWS:
                raise DataExportError("EXPORT_TOO_LARGE")
            read_limit = min(MAX_EXPORT_BYTES, ((MAX_EXPORT_BYTES - record_bytes) // 4) * 3)
            if upload["size_bytes"] > read_limit:
                raise DataExportError("EXPORT_TOO_LARGE")
            try:
                metadata, content = read_resume(store, output_dir=output_dir,
                                               profile_id=profile_id, identifier=upload["id"],
                                               connection=connection,
                                               deadline=deadline,
                                               timeout_code="EXPORT_TIMEOUT")
                # Include only verified bytes matching this export's DB snapshot.
                if any(metadata[key] != upload[key]
                       for key in ("id", "format", "size_bytes", "sha256")):
                    raise DataExportError("EXPORT_FILE_UNAVAILABLE")
            except UploadStorageTimeout as error:
                if getattr(error, "code", None) == "EXPORT_TIMEOUT":
                    raise DataExportError("EXPORT_TIMEOUT") from None
                raise DataExportError("EXPORT_FILE_UNAVAILABLE") from None
            except Exception:
                # Do not expose filesystem or persistence details in the API error.
                raise DataExportError("EXPORT_FILE_UNAVAILABLE") from None
            append_record({"id": metadata["id"], "format": metadata["format"],
                            "size_bytes": len(content), "sha256": metadata["sha256"],
                            "content_base64": base64.b64encode(content).decode("ascii")})
    return records


def export_profile_backup(store, profile_id: str, *, output_dir=None) -> dict:
    """Build a complete bounded JSON-compatible backup of safe profile records.

    Credential ciphertext, provider/session state, raw posting diagnostics,
    application traces/confirmations, attempt steps, and private document paths
    are intentionally excluded. When ``output_dir`` is provided, generated
    and uploaded profile document bytes are included only after path and digest
    verification. A caller omitting it gets a metadata-only relational snapshot.
    """
    with store.read_snapshot() as connection:
        profile = _profile(connection, profile_id)
        jobs = _jobs(connection, profile, profile_id)
        applications = _applications(connection, profile_id)
        profile_job_ids = _profile_job_ids(profile_id)
        route_ids = select(m.routes.c.id).join(
            profile_job_ids, profile_job_ids.c.job_id == m.routes.c.job_id,
        ).subquery("profile_export_route_ids")

        route_statement = (select(
            m.routes.c.id, m.routes.c.job_id, m.routes.c.company_id, m.routes.c.provider,
            m.routes.c.tenant, m.routes.c.requisition, m.routes.c.url,
        ).where(m.routes.c.id.in_(select(route_ids.c.id))).order_by(m.routes.c.id)
        .limit(MAX_EXPORT_ROWS + 1))
        route_rows = _collect_rows(connection, route_statement)
        for row in route_rows:
            row["url"] = _safe_url(row["url"])
        discovery_history = _discovery_history(connection, profile_id, jobs, route_rows)
        discovery_requests = _profile_rows(
            connection, m.company_discovery_requests, profile_id,
            ("id", "company_id", "company_source_id", "candidate_id", "trigger_job_id",
             "profile_version", "reasons", "highest_match_score", "created_at", "last_seen_at",
             "state", "revision", "selected_website"),
        )
        for row in discovery_requests:
            row["selected_website"] = _safe_url(row["selected_website"])
            row["reasons"], _ = _safe_discovery_reasons(row["reasons"])

        application_ids = select(m.applications.c.id).where(
            m.applications.c.profile_id == profile_id,
        ).subquery("profile_export_application_ids")
        related_specs = {
            "application_route_choices": (
                m.application_route_choices,
                ("id", "application_id", "route_id", "requested_mode", "state", "created_at"),
                m.application_route_choices.c.application_id.in_(select(application_ids.c.id)),
            ),
            "documents": (
                m.documents,
                ("id", "application_id", "kind", "version", "profile_version", "fact_ids",
                 "sha256", "template", "created_at", "generation_model"),
                m.documents.c.application_id.in_(select(application_ids.c.id)),
            ),
            "attempts": (
                m.attempts,
                ("id", "application_id", "state", "started_at"),
                m.attempts.c.application_id.in_(select(application_ids.c.id)),
            ),
        }
        related = {}
        for name, (table, columns, predicate) in related_specs.items():
            statement = select(*(table.c[column] for column in columns)).where(
                predicate).order_by(table.c.id).limit(MAX_EXPORT_ROWS + 1)
            related[name] = _collect_rows(connection, statement)

        outcome_binding_rows = _collect_rows(
            connection,
            select(
                resume_outcome_bindings.c.id,
                resume_outcome_bindings.c.application_id,
                resume_outcome_bindings.c.document_id,
                resume_outcome_bindings.c.document_version,
                resume_outcome_bindings.c.document_sha256,
                resume_outcome_bindings.c.variant_id,
                resume_outcome_bindings.c.reported_at,
                resume_outcome_bindings.c.applied_on,
                resume_outcome_bindings.c.created_at,
            ).where(
                resume_outcome_bindings.c.profile_id == profile_id,
                resume_outcome_bindings.c.retracted_at.is_(None),
            ).order_by(resume_outcome_bindings.c.id).limit(MAX_EXPORT_ROWS + 1),
        )
        outcome_event_statement = (
            select(resume_outcome_events.c.id, resume_outcome_events.c.binding_id,
                   resume_outcome_events.c.kind, resume_outcome_events.c.observed_at,
                   resume_outcome_events.c.created_at)
            .join(resume_outcome_bindings,
                  resume_outcome_events.c.binding_id == resume_outcome_bindings.c.id)
            .where(resume_outcome_bindings.c.profile_id == profile_id,
                   resume_outcome_bindings.c.retracted_at.is_(None),
                   resume_outcome_events.c.retracted_at.is_(None))
            .order_by(resume_outcome_events.c.id)
            .limit(MAX_EXPORT_ROWS + 1)
        )
        outcome_event_rows = _collect_rows(connection, outcome_event_statement)

        snapshot = {
            "schema_version": 2,
            "export_type": "profile_backup",
            "profile_id": profile_id,
            "profile": profile,
            "profile_versions": _profile_rows(connection, m.profile_versions, profile_id,
                                               ("id", "version", "contact", "answers")),
            "facts": _profile_rows(connection, m.facts, profile_id,
                                   ("id", "version", "fact_id", "kind", "text", "source",
                                    "verified", "user_approved", "confidence")),
            "settings": {
                "ai_task_settings": _profile_rows(connection, m.ai_task_settings, profile_id,
                                                   ("id", "task", "provider", "model", "updated_at")),
                "ai_cost_policy": _profile_rows(connection, m.ai_cost_policies, profile_id,
                                                 ("id", "minimum_score", "max_input_candidates",
                                                  "max_ai_candidates", "max_document_candidates", "updated_at")),
                "answer_confidence_policy": [
                    {key: value for key, value in row.items()
                     if not (key == "tier_thresholds" and value is None)}
                    for row in _profile_rows(
                        connection, m.answer_confidence_policies, profile_id,
                        ("id", "minimum_saved_answer_confidence",
                         "minimum_question_match_confidence", "tier_thresholds",
                         "updated_at"),
                    )
                ],
                "search_profiles": _profile_rows(connection, m.search_profiles, profile_id,
                                                   ("id", "name", "enabled", "criteria", "source_ids",
                                                    "created_at", "updated_at")),
            },
            "career_stories": _profile_rows(
                connection, m.career_stories, profile_id,
                ("id", "story_key", "revision", "profile_version", "kind", "title", "text",
                 "fact_ids", "fact_fingerprints", "tags", "allowed_uses", "review_status",
                 "review_note", "created_at", "reviewed_at"),
            ),
            "ai_evaluation_runs": _profile_rows(
                connection, m.ai_evaluation_runs, profile_id,
                ("id", "profile_version", "policy", "task_provider", "task_model",
                 "evaluated_candidate_count", "created_at"),
            ),
            "ai_job_evaluations": _profile_rows(
                connection, m.ai_job_evaluations, profile_id,
                ("id", "run_id", "job_id", "title", "company", "deterministic_score",
                 "category", "rationale", "created_at"),
            ),
            "ai_document_reviews": _profile_rows(
                connection, m.ai_document_reviews, profile_id,
                ("id", "run_id", "job_id", "reviewed_at"),
            ),
            "source_candidates": _profile_rows(
                connection, m.source_candidates, profile_id,
                ("id", "domain", "display_name", "site_type", "state", "first_seen_at",
                 "last_seen_at", "collection_enabled", "review_reason", "integration_issue"),
            ),
            "source_candidate_reviews": _profile_rows(
                connection, m.source_candidate_reviews, profile_id,
                ("id", "candidate_id", "state", "site_type", "reason", "api_feed_evidence_status",
                 "api_feed_evidence_reference", "api_feed_evidence_note", "access_terms_note",
                 "capabilities_limits_note", "expected_value_maintenance_note", "integration_issue",
                 "reviewed_at"),
            ),
            "company_discovery_requests": discovery_requests,
            "company_discovery_history": discovery_history,
            "jobs": jobs,
            "confirmed_company_names": _confirmed_company_names(connection, profile_id),
            "job_matches": _profile_rows(
                connection, m.matches, profile_id,
                ("id", "job_id", "profile_version", "score", "missing", "components"),
            ),
            "applications": applications,
            "application_routes": [_safe_json_value(row) for row in route_rows],
            "application_tracking": _application_tracking(
                connection, profile_id, applications),
            **related,
            "resume_revisions": _profile_rows(
                connection, m.resume_revisions, profile_id,
                ("id", "upload_id", "series_id", "label", "version", "created_at", "document_kind"),
            ),
            "uploaded_resumes": _profile_rows(
                connection, m.uploaded_resumes, profile_id,
                ("id", "filename", "format", "media_type", "size_bytes", "sha256", "status",
                 "created_at"),
            ),
            "document_files": (_document_file_records(store, connection, profile_id, output_dir)
                               if output_dir is not None else []),
            "resume_workspace_revisions": _profile_rows(
                connection, _resume_workspace.resume_workspace_revisions, profile_id,
                ("id", "job_id", "version", "profile_version", "job_fingerprint", "template_id",
                 "sections", "preview_fingerprint", "rendered_text", "source_refs", "created_at"),
            ),
            "resume_outcome_bindings": outcome_binding_rows,
            "resume_outcome_events": outcome_event_rows,
            "interview_prep_packs": _profile_rows(
                connection, m.interview_prep_packs, profile_id,
                ("id", "job_id", "pack_version", "profile_version", "job_fingerprint",
                 "selected_story_revision_ids", "questions", "talking_points", "star_prompts",
                 "missing_evidence", "export_text", "created_at"),
            ),
        }
        # Recorded approvals are the user's data. Restore never reinstates them,
        # matching its reset of answer verification and approval.
        approvals = _profile_rows(
            connection, m.answer_approvals, profile_id,
            ("id", "question", "answer_text", "fact_ids", "approved_at"),
        )
        if approvals:
            snapshot["answer_approvals"] = approvals
        _json_text(snapshot)  # enforce the serialized size limit before returning
        return _safe_json_value(snapshot)


def export_profile_json(store, profile_id: str, *, output_dir=None) -> str:
    """Return deterministic profile JSON, optionally with verified document bytes."""
    snapshot = export_profile_backup(store, profile_id, output_dir=output_dir)
    snapshot["export_type"] = "profile_json_export"
    return _json_text(snapshot)
