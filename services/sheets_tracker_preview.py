"""Offline, compare-first application tracker preview for sheet snapshots."""
from __future__ import annotations

import json
import math
import re
import unicodedata

from services.dedupe.signals import canonical_application_url


MAX_SNAPSHOT_ROWS = 2_000
MAX_SNAPSHOT_COLUMNS = 64
MAX_SNAPSHOT_CELL_CHARS = 4_096
MAX_SNAPSHOT_BYTES = 1_048_576
MAX_PREVIEW_APPLICATIONS = 1_000
MAX_PREVIEW_RESPONSE_BYTES = 2_097_152

DEFAULT_HEADERS = (
    "Company", "Title", "Application URL", "Status", "Created At", "Submitted At",
)

_FIELD_ALIASES = {
    "company": {"company", "companyname", "employer", "organization"},
    "title": {"title", "jobtitle", "position", "positiontitle", "role"},
    "application_url": {
        "applicationurl", "joburl", "postingurl", "url", "link",
        "applicationlink", "joblink", "postinglink", "canonicalurl",
    },
    "state": {"status", "applicationstatus", "state"},
    "created_at": {"created", "createdat", "dateadded", "addeddate"},
    "submitted_at": {"submitted", "submittedat", "dateapplied", "applieddate"},
}
_OUTPUT_FIELDS = ("company", "title", "application_url", "state", "created_at", "submitted_at")


class SheetsTrackerPreviewError(ValueError):
    """A local sheet snapshot cannot be safely previewed."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _normal_header(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in text if character.isalnum())


def _identity(value) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _validate_snapshot(headers, rows):
    if not isinstance(headers, list) or not isinstance(rows, list):
        raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT")
    if len(headers) > MAX_SNAPSHOT_COLUMNS or len(rows) > MAX_SNAPSHOT_ROWS:
        raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
    snapshot_size = 32
    for header in headers:
        if (not isinstance(header, str) or len(header) > 128
                or any(ord(character) < 32 for character in header)):
            raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT")
        try:
            snapshot_size += len(header.encode("utf-8")) + 4
        except UnicodeError:
            raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT") from None
        if snapshot_size > MAX_SNAPSHOT_BYTES:
            raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
    if not headers:
        if rows:
            raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT")
        headers = list(DEFAULT_HEADERS)
        used_defaults = True
    else:
        used_defaults = False

    for row in rows:
        if not isinstance(row, list) or len(row) > len(headers):
            raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT")
        if len(row) > MAX_SNAPSHOT_COLUMNS:
            raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
        for cell in row:
            if cell is None or isinstance(cell, (bool, int)):
                snapshot_size += len(str(cell)) + 1
                if snapshot_size > MAX_SNAPSHOT_BYTES:
                    raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
                continue
            if isinstance(cell, float):
                if not math.isfinite(cell):
                    raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT")
                snapshot_size += len(repr(cell)) + 1
                if snapshot_size > MAX_SNAPSHOT_BYTES:
                    raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
                continue
            if not isinstance(cell, str):
                raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT")
            if len(cell) > MAX_SNAPSHOT_CELL_CHARS:
                raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
            try:
                snapshot_size += len(cell.encode("utf-8")) + 2
            except UnicodeError:
                raise SheetsTrackerPreviewError("PREVIEW_INVALID_SNAPSHOT") from None
            if snapshot_size > MAX_SNAPSHOT_BYTES:
                raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
    return headers, rows, used_defaults


def _header_columns(headers):
    normalized = [_normal_header(header) for header in headers]
    columns = {}
    for field, aliases in _FIELD_ALIASES.items():
        if field == "application_url":
            url_like = {
                index for index, header in enumerate(headers)
                if {"url", "link"} & set(re.findall(
                    r"[a-z0-9]+", unicodedata.normalize("NFKC", header).casefold(),
                ))
            }
            columns[field] = [
                index for index, token in enumerate(normalized)
                if token in aliases or index in url_like
            ]
        else:
            columns[field] = [index for index, token in enumerate(normalized) if token in aliases]
    mapping = {field: indexes[0] if len(indexes) == 1 else None
               for field, indexes in columns.items()}
    ambiguous = [field for field, indexes in columns.items() if len(indexes) > 1]
    return columns, mapping, ambiguous


def _cell(row, index):
    if index is None or index >= len(row):
        return ""
    value = row[index]
    return value if isinstance(value, str) else ""


def _url_key(value):
    # canonical_application_url strips its input, so raw and stripped cells share one key.
    if not isinstance(value, str):
        return ""
    return canonical_application_url(value)


def _build_existing_index(rows, columns, url_columns):
    """Index the existing snapshot once so each proposal is a lookup, not a row scan.

    by_url maps a non-empty canonical URL to the row indexes that carry it (ascending).
    by_identity maps a (company, title) pair to (row_index, has_known_url, known_url_keys)
    in row order. Each existing cell is canonicalized exactly once.
    """
    by_url = {}
    by_identity = {}
    for row_index, row in enumerate(rows):
        known_keys = set()
        has_known = False
        for column in url_columns:
            value = _cell(row, column)
            if not value.strip():
                continue
            has_known = True
            key = _url_key(value)
            known_keys.add(key)
            if key:
                by_url.setdefault(key, []).append(row_index)
        identity = (_identity(_cell(row, columns["company"])),
                    _identity(_cell(row, columns["title"])))
        by_identity.setdefault(identity, []).append(
            (row_index, has_known, frozenset(known_keys)),
        )
    return by_url, by_identity


def _match_existing(app, existing_index, proposal_key, company_key, title_key):
    by_url, by_identity = existing_index
    matching_indexes = sorted(set(by_url.get(proposal_key, ()))) if proposal_key else []
    if matching_indexes:
        if len(matching_indexes) == 1:
            return "MATCHED", "CANONICAL_URL_MATCH", matching_indexes
        return "HELD", "AMBIGUOUS_CANONICAL_URL", matching_indexes

    if not company_key or not title_key:
        return None, None, []

    same_pair = by_identity.get((company_key, title_key), [])
    if len(same_pair) > 1:
        return "HELD", "AMBIGUOUS_COMPANY_TITLE", [index for index, _, _ in same_pair]
    if same_pair:
        row_index, has_known, known_keys = same_pair[0]
        # Any known URL conflicts unless it canonicalizes to exactly the proposal's key.
        conflict = has_known and (
            not proposal_key or any(key != proposal_key for key in known_keys)
        )
        if conflict:
            return "HELD", "CONFLICTING_KNOWN_URL", [row_index]
        return "MATCHED", "UNIQUE_COMPANY_TITLE_FALLBACK", [row_index]
    return None, None, []


def build_sheets_tracker_preview(headers, rows, applications, *, cell_sanitizer):
    """Return safe headers/mapping and only proposed new application rows.

    Existing cell values are used locally for comparisons and never returned.
    All positions in decision indexes are zero-based and exclude the header row.
    """
    headers, rows, used_defaults = _validate_snapshot(headers, rows)
    if not isinstance(applications, list) or len(applications) > MAX_PREVIEW_APPLICATIONS:
        raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
    if any(not isinstance(row, dict) for row in applications):
        raise SheetsTrackerPreviewError("PREVIEW_INVALID_APPLICATIONS")

    columns, mapping, ambiguous = _header_columns(headers)
    url_columns = columns["application_url"]
    existing_index = _build_existing_index(rows, mapping, url_columns)
    decisions = []
    proposed_rows = []
    # Proposals are indexed by canonical URL and by identity; entries are appended in
    # application order, so sorted application indexes reproduce the original order.
    prior_by_url = {}
    prior_by_identity = {}

    for app_index, app in enumerate(applications):
        proposal_key = _url_key(app.get("application_url"))
        company_key = _identity(app.get("company"))
        title_key = _identity(app.get("title"))
        status, reason, existing_indexes = _match_existing(
            app, existing_index, proposal_key, company_key, title_key,
        )
        if status is not None:
            decisions.append({
                "application_index": app_index,
                "decision": status,
                "reason": reason,
                "existing_row_indexes": existing_indexes,
            })
            continue

        if any(field in ambiguous for field in ("company", "title", "application_url")):
            decisions.append({
                "application_index": app_index, "decision": "HELD",
                "reason": "AMBIGUOUS_HEADER_MAPPING", "existing_row_indexes": [],
            })
            continue

        if mapping["company"] is None or mapping["title"] is None:
            decisions.append({
                "application_index": app_index, "decision": "HELD",
                "reason": "REQUIRED_HEADER_UNMAPPED", "existing_row_indexes": [],
            })
            continue
        if not _identity(app.get("company")) or not _identity(app.get("title")):
            decisions.append({
                "application_index": app_index, "decision": "HELD",
                "reason": "APPLICATION_IDENTITY_INCOMPLETE", "existing_row_indexes": [],
            })
            continue

        current_url = proposal_key
        identity = (company_key, title_key)
        # Same canonical URL duplicates regardless of identity. A same-identity prior
        # duplicates when neither side has a URL or the prior has no URL to conflict.
        same_identity = prior_by_identity.get(identity, [])
        if current_url:
            candidates = list(prior_by_url.get(current_url, ()))
            candidates.extend(entry for entry in same_identity if not entry[1])
        else:
            candidates = list(same_identity)
        duplicate_indexes = sorted({entry[0] for entry in candidates})
        if duplicate_indexes:
            decisions.append({
                "application_index": app_index, "decision": "SUPPRESSED",
                "reason": "DUPLICATE_PROPOSED_APPLICATION",
                "existing_row_indexes": [],
                "prior_application_indexes": duplicate_indexes,
            })
            continue

        cells = [""] * len(headers)
        for field in _OUTPUT_FIELDS:
            column = mapping.get(field)
            if column is None:
                continue
            try:
                value = cell_sanitizer(app.get(field))
            except (TypeError, ValueError, RecursionError):
                raise SheetsTrackerPreviewError("PREVIEW_INVALID_APPLICATIONS") from None
            if not isinstance(value, str):
                raise SheetsTrackerPreviewError("PREVIEW_INVALID_APPLICATIONS")
            if len(value) > MAX_SNAPSHOT_CELL_CHARS:
                raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
            cells[column] = value
        proposed_index = len(proposed_rows)
        proposed_rows.append({"application_index": app_index, "cells": cells})
        entry = (app_index, current_url)
        if current_url:
            prior_by_url.setdefault(current_url, []).append(entry)
        prior_by_identity.setdefault(identity, []).append(entry)
        decisions.append({
            "application_index": app_index, "decision": "PROPOSED",
            "reason": "NO_EXISTING_MATCH", "existing_row_indexes": [],
            "proposed_row_index": proposed_index,
        })

    result = {
        "preview_only": True,
        "preserved_header_count": len(headers),
        "default_headers": list(DEFAULT_HEADERS) if used_defaults else None,
        "header_mapping": mapping,
        "ambiguous_header_fields": ambiguous,
        "existing_row_count": len(rows),
        "proposed_rows": proposed_rows,
        "decisions": decisions,
    }
    try:
        response_size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":"),
                                      allow_nan=False).encode("utf-8"))
    except (UnicodeError, TypeError, ValueError, RecursionError):
        raise SheetsTrackerPreviewError("PREVIEW_INVALID_APPLICATIONS") from None
    if response_size > MAX_PREVIEW_RESPONSE_BYTES:
        raise SheetsTrackerPreviewError("PREVIEW_TOO_LARGE")
    return result
