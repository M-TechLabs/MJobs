"""Read-only, profile-scoped dynamic application field metadata."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound

from apps.api.application_form_review import (
    _KIND as _FORM_REVIEW_KIND,
    _application_route,
    _frozen_review_input,
    _input_fingerprint,
)
from packages.persistence import models as m
from packages.persistence.store import identity
from services.applications.preflight import (
    _APPLICATION_CONTEXT,
    _DOCUMENT_KINDS,
    _PROFILE_PATH,
    _PROFILE_PATHS,
    latest_preflight,
)


_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
_FIELD_KINDS = {"text", "select", "boolean", "choice", "email", "number", "date", "file"}
_MAX_FIELDS = 200
_MAX_CHOICES = 100
_MAX_TEXT = 500
_MAX_SECTIONS = 32
_MAX_REPEATABLE_ROWS = 20
_BLOCKED_PREFLIGHT_REASONS = (
    "INVALID_QUESTION_METADATA",
    "INVALID_ANSWER_REVIEW_POLICY",
    "QUESTION_METADATA_UNAVAILABLE",
    "UNSUPPORTED_ATS",
    "ANSWER_POLICY_UNAVAILABLE",
    "STALE_PREFLIGHT",
)
_SUPPORTING_SELECTION_ACTIONS = (
    "APPLICATION_SUPPORTING_DOCUMENTS_SELECTED",
)
_MAPPING_TARGET_KEYS = (
    "fact_ids",
    "answer_ids",
    "profile_paths",
    "document_kinds",
    "application_context",
)
_MAX_MAPPING_TARGETS = 50
_MAPPING_TARGET_PATTERN = {
    "fact_ids": (_IDENTIFIER, None),
    "answer_ids": (_IDENTIFIER, None),
    "profile_paths": (_PROFILE_PATH, _PROFILE_PATHS),
    "document_kinds": (_IDENTIFIER, _DOCUMENT_KINDS),
    "application_context": (_IDENTIFIER, _APPLICATION_CONTEXT),
}


def _snapshot(report: Mapping) -> dict:
    return {
        "profile_version": report.get("profile_version"),
        "document_version": report.get("document_version"),
        "route_id": report.get("route_id"),
        "metadata_fingerprint": report.get("metadata_fingerprint"),
    }


def _field_type(value) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.casefold()
    aliases = {
        "textarea": "text",
        "select-one": "select",
        "select-multiple": "select",
        "radio": "choice",
        "checkbox": "boolean",
    }
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in _FIELD_KINDS else None


def _workday_field_type(value) -> str | None:
    """Normalize Workday envelope controls without changing generic mappings."""
    if isinstance(value, str) and value.casefold() in {"tel", "url", "password"}:
        return "text"
    return _field_type(value)


def _fields(report: Mapping) -> list[dict] | None:
    """Project a complete safe metadata snapshot, or fail closed as a whole."""
    source = report.get("dynamic_fields", report.get("mappings"))
    if not isinstance(source, list) or not source or len(source) > _MAX_FIELDS:
        return None
    fields = []
    seen = set()
    required_keys = {"required", "visible", "repeatable"}
    for item in source:
        if not isinstance(item, Mapping):
            return None
        field_id = item.get("field_id", item.get("question_id"))
        label = item.get("label", item.get("question"))
        kind = _field_type(item.get("type") or item.get("kind")
                           or item.get("input_type") or item.get("tag"))
        dependent_on = item.get("depends_on", item.get("dependent_on"))
        choices = item.get("options", item.get("choices"))
        section_id = item.get("section_id", item.get("optional_section_id"))
        if section_id is None and isinstance(item.get("optional_sections"), list):
            section_id = item["optional_sections"][0] if len(item["optional_sections"]) == 1 else None
        repeatable_group = item.get("repeatable_group")
        min_rows = item.get("repeatable_min_rows")
        max_rows = item.get("repeatable_max_rows")
        sensitivity = item.get("sensitivity", "UNKNOWN")
        ambiguous = item.get("ambiguous") is True
        type_explicit = item.get("type_explicit") is True
        manual_review = (item.get("manual_review_required") is not False
                         or sensitivity != "STANDARD" or ambiguous or not type_explicit)
        if (not isinstance(field_id, str) or not _IDENTIFIER.fullmatch(field_id)
                or field_id in seen or not required_keys.issubset(item)
                or not isinstance(label, str) or not label.strip() or len(label) > _MAX_TEXT):
            return None
        if (kind is None
                or type(item.get("required")) is not bool
                or type(item.get("visible")) is not bool
                or type(item.get("repeatable")) is not bool
                or (dependent_on is not None and (
                    not isinstance(dependent_on, str) or not _IDENTIFIER.fullmatch(dependent_on)))
                or (section_id is not None and (
                    not isinstance(section_id, str) or not _IDENTIFIER.fullmatch(section_id)))
                or (repeatable_group is not None and (
                    not isinstance(repeatable_group, str)
                    or not _IDENTIFIER.fullmatch(repeatable_group)))
                or ((min_rows is None) != (max_rows is None))
                or ((min_rows is not None or max_rows is not None)
                    and (repeatable_group is None or item.get("repeatable") is not True
                         or type(min_rows) is not int or type(max_rows) is not int
                         or min_rows < 0 or max_rows < 1 or min_rows > max_rows
                         or max_rows > _MAX_REPEATABLE_ROWS))
                or not isinstance(choices, list) or len(choices) > _MAX_CHOICES
                or not isinstance(sensitivity, str)
                or sensitivity not in {"STANDARD", "SENSITIVE", "CREDENTIAL", "UNKNOWN"}
                or ("supported" in item and type(item.get("supported")) is not bool)
                or ("manual_review_required" in item
                    and type(item.get("manual_review_required")) is not bool)
                or ("ambiguous" in item and type(item.get("ambiguous")) is not bool)
                or any(not isinstance(choice, str) or not choice.strip() or len(choice) > _MAX_TEXT
                       for choice in choices)):
            return None
        normalized_choices = [" ".join(choice.split()) for choice in choices]
        if len(set(normalized_choices)) != len(normalized_choices):
            return None
        seen.add(field_id)
        supported_kind = kind in {"text", "select", "boolean"}
        supported = (item.get("supported") is True and not manual_review and supported_kind)
        field = {
            "id": field_id,
            "label": ("Sensitive or ambiguous question requires manual review"
                      if manual_review and sensitivity != "STANDARD" or ambiguous
                      else "Unsupported field requires manual review" if not supported_kind
                      else " ".join(label.split())),
            "type": kind,
            "required": item["required"],
            "visible": item["visible"],
            "depends_on": dependent_on,
            "options": [] if manual_review else normalized_choices,
            "repeatable": item["repeatable"],
            "supported": supported,
            "sensitive": sensitivity != "STANDARD",
            "manual_review_required": manual_review or not supported_kind,
        }
        if item.get("condition") is not None:
            condition = item["condition"]
            if (not isinstance(condition, Mapping) or set(condition) != {"question_id", "equals"}
                    or dependent_on is None
                    or not isinstance(condition.get("question_id"), str)
                    or not _IDENTIFIER.fullmatch(condition["question_id"])
                    or condition.get("question_id") != dependent_on
                    or not isinstance(condition.get("equals"), str)
                    or len(condition["equals"]) > _MAX_TEXT):
                return None
            field["condition"] = {"question_id": dependent_on,
                                  "equals": " ".join(condition["equals"].split())}
        if item.get("options_by") is not None:
            options_by = item["options_by"]
            if (not isinstance(options_by, Mapping)
                    or set(options_by) != {"question_id", "choices"}
                    or not isinstance(options_by.get("question_id"), str)
                    or not _IDENTIFIER.fullmatch(options_by["question_id"])
                    or options_by.get("question_id") != dependent_on
                    or not isinstance(options_by.get("choices"), Mapping)
                    or not 1 <= len(options_by["choices"]) <= _MAX_CHOICES):
                return None
            by_value = {}
            for parent_value, options in options_by["choices"].items():
                if (not isinstance(parent_value, str) or len(parent_value) > _MAX_TEXT
                        or not isinstance(options, list) or not options
                        or len(options) > _MAX_CHOICES
                        or any(not isinstance(value, str) or not value.strip()
                               or len(value) > _MAX_TEXT for value in options)):
                    return None
                normalized_parent = " ".join(parent_value.split())
                if not normalized_parent or normalized_parent in by_value:
                    return None
                by_value[normalized_parent] = [" ".join(value.split()) for value in options]
            field["options_by"] = by_value
        if section_id is not None:
            field["section_id"] = section_id
        if repeatable_group is not None:
            field.update({
                "repeatable_group": repeatable_group,
                "repeatable_min_rows": min_rows,
                "repeatable_max_rows": max_rows,
            })
        fields.append(field)
    fields_by_id = {field["id"]: field for field in fields}
    for field in fields:
        parent = field["depends_on"]
        if parent is None:
            continue
        parent_field = fields_by_id.get(parent)
        if (parent == field["id"] or parent_field is None
                or field["type"] not in {"select", "choice"}
                or parent_field["type"] not in {"select", "choice"}):
            return None
    parents = {field["id"]: field["depends_on"] for field in fields}
    visiting = set()
    visited = set()

    def has_cycle(field_id: str) -> bool:
        if field_id in visiting:
            return True
        if field_id in visited:
            return False
        visiting.add(field_id)
        parent = parents[field_id]
        if parent is not None and has_cycle(parent):
            return True
        visiting.remove(field_id)
        visited.add(field_id)
        return False

    if any(has_cycle(field_id) for field_id in parents):
        return None
    # Process parents first so a review restriction propagates through chains
    # regardless of the order in which the persisted fields were supplied.
    projected = set()

    def redact_dependency(field_id: str) -> None:
        if field_id in projected:
            return
        field = fields_by_id[field_id]
        parent_id = field["depends_on"]
        if parent_id is not None:
            redact_dependency(parent_id)
            parent = fields_by_id[parent_id]
            if (("condition" in field or "options_by" in field)
                    and (field["manual_review_required"] or parent["manual_review_required"])):
                field.pop("condition", None)
                field.pop("options_by", None)
                field["options"] = []
                field["supported"] = False
                field["manual_review_required"] = True
        projected.add(field_id)

    for field_id in parents:
        redact_dependency(field_id)
    return fields


def _sections(report: Mapping, fields: list[dict]) -> list[dict] | None:
    source = report.get("optional_sections", [])
    if isinstance(source, Mapping):
        if any(not isinstance(value, Mapping) for value in source.values()):
            return None
        source = [dict(value, section_id=section_id)
                  for section_id, value in source.items()]
    if not isinstance(source, list) or len(source) > _MAX_SECTIONS:
        return None
    field_by_id = {field["id"]: field for field in fields}
    sections = []
    seen = set()
    assigned_fields = set()
    for item in source:
        if not isinstance(item, Mapping):
            return None
        section_id = item.get("section_id", item.get("id"))
        label = item.get("label")
        field_ids = item.get("question_ids", item.get("field_ids"))
        if (not isinstance(section_id, str) or not _IDENTIFIER.fullmatch(section_id)
                or section_id in seen
                or (label is not None and (not isinstance(label, str)
                    or not label.strip() or len(label) > _MAX_TEXT))
                or not isinstance(field_ids, list) or not field_ids
                or len(field_ids) > _MAX_FIELDS
                or any(not isinstance(field_id, str) for field_id in field_ids)
                or len(set(field_ids)) != len(field_ids)
                or any(field_id not in field_by_id for field_id in field_ids)
                or assigned_fields.intersection(field_ids)
                or any(field_by_id[field_id].get("section_id") not in (None, section_id)
                       for field_id in field_ids)
                or any(key in item and type(item[key]) is not bool
                       for key in ("required", "visible", "expanded"))):
            return None
        seen.add(section_id)
        assigned_fields.update(field_ids)
        for field_id in field_ids:
            field_by_id[field_id]["section_id"] = section_id
        section = {"id": section_id, "field_ids": field_ids}
        if isinstance(label, str):
            section["label"] = " ".join(label.split())
        for key in ("required", "visible", "expanded"):
            if key in item:
                section[key] = item[key]
        sections.append(section)
    if any(field.get("section_id") is not None and field["section_id"] not in seen
           for field in fields):
        return None
    return sections


def _repeatable_groups(fields: list[dict]) -> list[dict] | None:
    groups = {}
    for field in fields:
        group_id = field.get("repeatable_group")
        bounds = (field.get("repeatable_min_rows"), field.get("repeatable_max_rows"))
        if group_id is None:
            continue
        if bounds == (None, None):
            return None
        group = groups.setdefault(group_id, {"bounds": bounds, "field_ids": []})
        if group["bounds"] != bounds:
            return None
        group["field_ids"].append(field["id"])
    return [{
        "id": group_id,
        "field_ids": sorted(group["field_ids"]),
        "minimum_rows": group["bounds"][0],
        "maximum_rows": group["bounds"][1],
    } for group_id, group in sorted(groups.items())]


def _field_fingerprint(profile_id: str, application_id: str,
                       application: Mapping, report_snapshot: Mapping,
                       fields: list[dict], optional_sections: list[dict],
                       repeatable_groups: list[dict], *,
                       form_revision=None,
                       supporting_context: Mapping | None = None,
                       stored_mappings: list[dict] | None = None) -> str:
    content = {
        "schema_version": 1,
        "profile_id": profile_id,
        "application_id": application_id,
        "profile_version": application.get("profile_version"),
        "document_version": application.get("document_version"),
        "route_id": application.get("route_id"),
        "source_fingerprint": report_snapshot.get("metadata_fingerprint"),
        "form_revision": form_revision,
        "supporting_documents": (
            dict(supporting_context) if isinstance(supporting_context, Mapping) else None
        ),
        "required_form_mappings": stored_mappings,
        "fields": fields,
        "optional_sections": optional_sections,
        "repeatable_groups": repeatable_groups,
    }
    encoded = json.dumps(content, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_timestamp(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _supporting_context(store, profile_id: str, application_id: str,
                        report: Mapping | None, *,
                        reference_timestamp=None) -> tuple[dict | None, str | None]:
    """Validate selected supporting revisions against the preflight receipt."""
    from services.applications.supporting_documents import list_selection

    try:
        selection = list_selection(store, profile_id, application_id)
    except Exception:
        return None, "DYNAMIC_FIELDS_STALE"
    if not isinstance(selection, Mapping):
        return None, "DYNAMIC_FIELDS_STALE"
    selected_ids = selection.get("selected_revision_ids")
    unavailable_ids = selection.get("unavailable_revision_ids")
    available = selection.get("available")
    if (not isinstance(selected_ids, list) or not isinstance(unavailable_ids, list)
            or not isinstance(available, list)
            or any(not isinstance(value, str) or not _IDENTIFIER.fullmatch(value)
                   for value in (*selected_ids, *unavailable_ids))
            or len(set(selected_ids)) != len(selected_ids)
            or len(set(unavailable_ids)) != len(unavailable_ids)
            or not set(unavailable_ids).issubset(selected_ids)):
        return None, "DYNAMIC_FIELDS_STALE"
    by_id = {}
    for row in available:
        if (not isinstance(row, Mapping)
                or not isinstance(row.get("revision_id"), str)
                or not _IDENTIFIER.fullmatch(row["revision_id"])
                or row["revision_id"] in by_id):
            continue
        by_id[row["revision_id"]] = {
            key: row.get(key) for key in (
                "revision_id", "document_kind", "label", "version",
                "filename", "format", "size_bytes",
            )
        }
    selected_rows = []
    for revision_id in sorted(selected_ids):
        row = by_id.get(revision_id)
        if row is None:
            if revision_id not in unavailable_ids:
                return None, "DYNAMIC_FIELDS_STALE"
            selected_rows.append({"revision_id": revision_id, "unavailable": True})
        else:
            selected_rows.append({**row, "unavailable": False})
    context = {
        "selected_revision_ids": sorted(selected_ids),
        "unavailable_revision_ids": sorted(unavailable_ids),
        "selected": selected_rows,
    }
    if unavailable_ids:
        return context, "DYNAMIC_FIELDS_STALE"

    with store.engine.connect() as connection:
        selection_event = connection.execute(select(
            m.audit.c.timestamp,
        ).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action.in_(_SUPPORTING_SELECTION_ACTIONS),
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).first()
        preflight_row = None
        if reference_timestamp is not None:
            preflight_row = (reference_timestamp,)
        elif isinstance(report, Mapping):
            event_id = report.get("event_id")
            if isinstance(event_id, str):
                preflight_row = connection.execute(select(
                    m.audit.c.timestamp,
                ).where(m.audit.c.id == event_id)).first()
    if selection_event is not None:
        selection_at = _parse_timestamp(selection_event[0])
        preflight_at = (_parse_timestamp(preflight_row[0])
                        if preflight_row is not None else None)
        if selection_at is None or preflight_at is None or selection_at > preflight_at:
            return context, "DYNAMIC_FIELDS_STALE"
    return context, None


def _validated_dynamic_snapshot(report: Mapping) -> tuple[dict | None, bool]:
    """Validate the persisted dynamic-form snapshot when one is present."""
    metadata_fingerprint = report.get("metadata_fingerprint")
    fields_fingerprint = report.get("dynamic_fields_fingerprint")
    if (fields_fingerprint is not None
            and (not isinstance(fields_fingerprint, str)
                 or fields_fingerprint != metadata_fingerprint)):
        return None, False
    snapshot = report.get("dynamic_form_metadata")
    if snapshot is None:
        return None, True
    if not isinstance(snapshot, Mapping):
        return None, False
    if (type(snapshot.get("schema_version")) is not int
            or snapshot["schema_version"] != 1
            or not isinstance(metadata_fingerprint, str)
            or not _FINGERPRINT.fullmatch(metadata_fingerprint)
            or snapshot.get("fingerprint") != metadata_fingerprint):
        return None, False
    digest = snapshot.get("snapshot_fingerprint")
    if not isinstance(digest, str) or not _FINGERPRINT.fullmatch(digest):
        return None, False
    canonical = {key: value for key, value in snapshot.items()
                 if key != "snapshot_fingerprint"}
    try:
        encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError):
        return None, False
    if hashlib.sha256(encoded).hexdigest() != digest:
        return None, False
    scope = snapshot.get("scope")
    if (not isinstance(scope, Mapping)
            or set(scope) != {"provider", "tenant", "requisition", "revision"}
            or any(scope.get(key) != report.get(key)
                   for key in ("provider", "tenant", "requisition"))
            or type(scope.get("revision")) is not int
            or scope["revision"] < 1
            or any(not isinstance(scope.get(key), str)
                   or not _IDENTIFIER.fullmatch(scope[key])
                   for key in ("provider", "tenant", "requisition"))):
        return None, False
    fields = snapshot.get("fields")
    if (not isinstance(fields, list) or not fields or len(fields) > _MAX_FIELDS
            or any(not isinstance(field, Mapping) for field in fields)):
        return None, False
    if "dynamic_fields" in report and report["dynamic_fields"] != fields:
        return None, False
    mappings = report.get("mappings")
    if isinstance(mappings, list):
        expected = {
            "metadata_provider": scope["provider"],
            "metadata_tenant": scope["tenant"],
            "metadata_requisition": scope["requisition"],
            "metadata_revision": scope["revision"],
        }
        for row in mappings:
            if not isinstance(row, Mapping):
                continue
            for key, value in expected.items():
                if key in row and row[key] != value:
                    return None, False
    snapshot_sections = snapshot.get("optional_sections")
    if (not isinstance(snapshot_sections, list)
            or len(snapshot_sections) > _MAX_SECTIONS):
        return None, False
    if "optional_sections" in report and report["optional_sections"] != [
            {"id": section.get("section_id"), "field_ids": section.get("field_ids")}
            if isinstance(section, Mapping) else section
            for section in snapshot_sections]:
        return None, False
    return dict(snapshot), True


def _valid_mapping_targets(row: Mapping) -> bool:
    for key in _MAPPING_TARGET_KEYS:
        values = row.get(key)
        if not isinstance(values, list):
            return False
        pattern, allowed = _MAPPING_TARGET_PATTERN[key]
        if (len(values) > _MAX_MAPPING_TARGETS
                or any(not isinstance(value, str) or not value
                       or len(value) > _MAX_TEXT for value in values)
                or len(set(values)) != len(values)):
            return False
        if any(not pattern.fullmatch(value)
               or (allowed is not None and value not in allowed)
               for value in values):
            return False
    return True


def _mapping_row_valid(row) -> bool:
    return (
        isinstance(row, Mapping)
        and isinstance(row.get("question_id"), str)
        and bool(_IDENTIFIER.fullmatch(row["question_id"]))
        and isinstance(row.get("question"), str)
        and bool(row["question"].strip())
        and len(row["question"]) <= _MAX_TEXT
        and _valid_mapping_targets(row)
    )


def _legacy_mapping_row(row):
    """Return (identifier, normalized question, targets, has_target_evidence)."""
    if not isinstance(row, Mapping):
        return None
    field_id = row.get("field_id")
    question_id = row.get("question_id")
    for value in (field_id, question_id):
        if value is not None and (not isinstance(value, str)
                                  or not _IDENTIFIER.fullmatch(value)):
            return None
    identifier = field_id if field_id is not None else question_id
    if identifier is None:
        return None
    question = row.get("question", row.get("label"))
    if (not isinstance(question, str) or not question.strip()
            or len(question) > _MAX_TEXT):
        return None
    has_targets = False
    targets = {}
    for key in _MAPPING_TARGET_KEYS:
        if key not in row:
            targets[key] = []
            continue
        has_targets = True
        values = row[key]
        pattern, allowed = _MAPPING_TARGET_PATTERN[key]
        if (not isinstance(values, list) or len(values) > _MAX_MAPPING_TARGETS
                or any(not isinstance(value, str) or not value
                       or len(value) > _MAX_TEXT for value in values)
                or len(set(values)) != len(values)
                or any(not pattern.fullmatch(value)
                       or (allowed is not None and value not in allowed)
                       for value in values)):
            return None
        targets[key] = sorted(values)
    return identifier, " ".join(question.split()), targets, has_targets


def _profile_path_value(profile: Mapping, path: str):
    if path in {"name", "email"}:
        value = profile.get(path)
    elif path.startswith("preferences."):
        preferences = profile.get("preferences")
        value = (preferences.get(path.split(".", 1)[1])
                 if isinstance(preferences, Mapping) else None)
    else:
        return None
    return value if isinstance(value, str) and value.strip() else None


def _approved_records(rows) -> dict[str, dict]:
    approved = {}
    if not isinstance(rows, list):
        return approved
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        identifier = row.get("fact_id", row.get("id"))
        confidence = row.get("confidence")
        if (isinstance(identifier, str) and identifier
                and row.get("verified") is True
                and row.get("user_approved") is True
                and type(confidence) in (int, float)
                and confidence >= 80
                and isinstance(row.get("source"), str) and row["source"].strip()
                and isinstance(row.get("text"), str) and row["text"].strip()):
            record = {
                "text": row["text"],
                "source": row["source"],
                "verified": True,
                "user_approved": True,
                "confidence": confidence,
            }
            if isinstance(row.get("kind"), str):
                record["kind"] = row["kind"]
            if isinstance(row.get("question"), str):
                record["question"] = row["question"]
            approved[identifier] = record
    return approved


def _current_document_records(store, application: Mapping) -> dict[str, list[dict]]:
    """Return exactly one validated active generated target per required kind."""
    by_kind: dict[str, list[dict]] = {}
    from services.documents.archive_store import latest_archive_events

    application_id = application.get("id")
    document_version = application.get("document_version")
    profile_version = application.get("profile_version")
    if (not isinstance(application_id, str)
            or type(document_version) is not int or document_version < 1
            or not isinstance(profile_version, str)):
        return by_kind
    with store.engine.connect() as connection:
        archive_events = latest_archive_events(
            None,
            profile_id=application.get("profile_id"),
            application_id=application_id,
            connection=connection,
        )
        latest_by_id = {
            event["document_id"]: event for event in archive_events
            if isinstance(event.get("document_id"), str)
        }
        archived_ids = {
            document_id for document_id, event in latest_by_id.items()
            if event["action"] == "DOCUMENT_ARCHIVED"
        }
        archived_same_version: dict[str, dict[str, Mapping]] = {}
        for document_id, event in latest_by_id.items():
            if event["action"] != "DOCUMENT_ARCHIVED":
                continue
            payload = event.get("payload")
            if (not isinstance(payload, Mapping)
                    or payload.get("revision_type") != "GENERATED"
                    or payload.get("kind") not in _DOCUMENT_KINDS
                    or payload.get("version") != document_version):
                continue
            archived_same_version.setdefault(
                payload["kind"], {},
            )[document_id] = payload
        rows = connection.execute(select(
            m.documents.c.id,
            m.documents.c.kind,
            m.documents.c.version,
            m.documents.c.profile_version,
            m.documents.c.files,
            m.documents.c.sha256,
            m.documents.c.fact_ids,
            m.documents.c.template,
            m.documents.c.generation_model,
            m.documents.c.generation_context,
        ).where(
            m.documents.c.application_id == application_id,
            m.documents.c.version == document_version,
        )).mappings()
        active_by_kind: dict[str, list[dict]] = {}
        for row in rows:
            kind = row["kind"]
            if (kind not in _DOCUMENT_KINDS or row["id"] in archived_ids):
                continue
            active_by_kind.setdefault(kind, []).append(dict(row))
    for kind, active_rows in active_by_kind.items():
        # More than one active generated document for the same kind/version is
        # an ambiguous replacement (for example an unselected reviewed row and
        # a regenerated row sharing one version), never one safe target.
        if len(active_rows) != 1:
            continue
        row = active_rows[0]
        document_id = row["id"]
        if (not isinstance(document_id, str)
                or not _FINGERPRINT.fullmatch(document_id)):
            continue
        expected_ids = {identity(application_id, kind, document_version)}
        if kind == "cover-letter" and document_version > 1:
            expected_ids.add(identity(
                "reviewed-cover-letter", application_id,
                document_version - 1, document_version,
            ))
        if document_id not in expected_ids:
            continue
        if (row["version"] != document_version
                or row["profile_version"] != profile_version):
            continue
        archive_event = latest_by_id.get(document_id)
        restored_exact = False
        if archive_event is not None:
            if archive_event["action"] != "DOCUMENT_ARCHIVE_RESTORED":
                continue
            archived_payload = archive_event.get("payload")
            if (not isinstance(archived_payload, Mapping)
                    or archived_payload.get("revision_type") != "GENERATED"
                    or archived_payload.get("kind") != kind
                    or archived_payload.get("version") != document_version
                    or archived_payload.get("profile_version") != profile_version
                    or archived_payload.get("sha256") != row["sha256"]):
                continue
            restored_exact = True
        if archived_same_version.get(kind) and not restored_exact:
            # This version's original required document was withdrawn and a
            # different active document row took its place.  Only an exact
            # restored document or a new document version (reviewed repair) is
            # allowed.
            continue
        sha256 = row["sha256"]
        files = row["files"]
        fact_ids = row["fact_ids"]
        context = row["generation_context"]
        if (not isinstance(sha256, Mapping) or not sha256
                or any(not isinstance(key, str)
                       or not isinstance(value, str)
                       or not _FINGERPRINT.fullmatch(value)
                       for key, value in sha256.items())):
            continue
        if (not isinstance(files, Mapping) or set(files) != set(sha256)
                or any(not isinstance(key, str) or not isinstance(value, str)
                       or not value for key, value in files.items())):
            continue
        if (not isinstance(fact_ids, list)
                or any(not isinstance(value, str) for value in fact_ids)):
            continue
        if (not isinstance(context, Mapping)
                or not _valid_generated_claim_validation(
                    context.get("claim_validation"))):
            continue
        if kind == "resume":
            audit = context.get("jd_quality_audit")
            if (not isinstance(audit, Mapping)
                    or audit.get("document_id") != document_id
                    or audit.get("application_id") != application_id
                    or audit.get("document_version") != document_version
                    or audit.get("profile_version") != profile_version
                    or audit.get("artifact_sha256") != sha256):
                continue
        try:
            context_digest = hashlib.sha256(json.dumps(
                context, sort_keys=True, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")).hexdigest()
        except (TypeError, ValueError, RecursionError, UnicodeError):
            continue
        by_kind[kind] = [{
            "id": document_id,
            "kind": kind,
            "version": row["version"],
            "profile_version": row["profile_version"],
            "files": {str(key): files[key] for key in sorted(files)},
            "sha256": {str(key): sha256[key] for key in sorted(sha256)},
            "fact_ids": sorted(fact_ids),
            "template": row["template"] if isinstance(row["template"], str) else None,
            "generation_model": (
                row["generation_model"]
                if isinstance(row["generation_model"], str) else None
            ),
            "generation_context_sha256": context_digest,
        }]
    return by_kind


def _valid_generated_claim_validation(value) -> bool:
    if not isinstance(value, Mapping):
        return False
    strategy = value.get("strategy")
    claims = value.get("claims")
    return (
        isinstance(strategy, str) and bool(strategy.strip())
        and isinstance(claims, list) and bool(claims)
        and all(isinstance(row, Mapping) for row in claims)
    )


def _resolve_required_targets(store, targets: Mapping, profile: Mapping,
                              application: Mapping, cache: dict):
    """Resolve required mapping targets to bounded current values, or fail closed."""
    resolved = {}
    if targets["fact_ids"]:
        if cache.get("facts") is None:
            cache["facts"] = _approved_records(profile.get("facts"))
        if not set(targets["fact_ids"]).issubset(cache["facts"]):
            return None
        resolved["fact_ids"] = {
            key: cache["facts"][key] for key in targets["fact_ids"]
        }
    if targets["answer_ids"]:
        if cache.get("answers") is None:
            cache["answers"] = _approved_records(profile.get("answers"))
        if not set(targets["answer_ids"]).issubset(cache["answers"]):
            return None
        resolved["answer_ids"] = {
            key: cache["answers"][key] for key in targets["answer_ids"]
        }
    if targets["profile_paths"]:
        values = {}
        for path in targets["profile_paths"]:
            value = _profile_path_value(profile, path)
            if value is None:
                return None
            values[path] = value
        resolved["profile_paths"] = values
    if targets["document_kinds"]:
        if cache.get("documents") is None:
            cache["documents"] = _current_document_records(store, application)
        if not set(targets["document_kinds"]).issubset(cache["documents"]):
            return None
        resolved["document_kinds"] = {
            key: cache["documents"][key] for key in targets["document_kinds"]
        }
    if targets["application_context"]:
        app_id = application.get("id")
        if not isinstance(app_id, str) or not app_id.strip():
            return None
        resolved["application_context"] = {
            key: app_id for key in targets["application_context"]
        }
    return resolved


def _validated_required_mappings(store, application: Mapping, profile: Mapping,
                                 report: Mapping,
                                 snapshot_metadata: Mapping) -> tuple[list[dict] | None, bool]:
    """Validate stored form mappings against the selected form snapshot and current inputs."""
    mappings = report.get("mappings")
    pass_result = report.get("result") == "PASS"
    cache = {"facts": None, "answers": None, "documents": None}
    if snapshot_metadata is None:
        if mappings is None:
            return None, True
        if not isinstance(mappings, list) or len(mappings) > _MAX_FIELDS:
            return None, False
        parsed = {}
        for row in mappings:
            item = _legacy_mapping_row(row)
            if item is None:
                return None, False
            identifier, question, targets, has_targets = item
            if identifier in parsed:
                return None, False
            parsed[identifier] = {
                "question": question,
                "targets": targets,
                "has_targets": has_targets,
                "required": row.get("required") is True,
            }
        canonical = []
        for identifier in sorted(parsed):
            item = parsed[identifier]
            entry = {
                "question_id": identifier,
                "question": item["question"],
                "targets": item["targets"],
            }
            if pass_result and item["required"] and item["has_targets"]:
                if not any(item["targets"].values()):
                    return None, False
                resolved = _resolve_required_targets(
                    store, item["targets"], profile, application, cache,
                )
                if resolved is None:
                    return None, False
                entry["resolved"] = resolved
            canonical.append(entry)
        return canonical, True

    fields = snapshot_metadata.get("fields")
    if (not isinstance(mappings, list) or len(mappings) > _MAX_FIELDS
            or not isinstance(fields, list) or not fields):
        return None, False
    by_question = {}
    for row in mappings:
        if not _mapping_row_valid(row):
            return None, False
        question_id = row["question_id"]
        if question_id in by_question:
            return None, False
        by_question[question_id] = row
    fields_by_question = {}
    for field in fields:
        if not isinstance(field, Mapping):
            return None, False
        question_id = field.get("question_id")
        if (not isinstance(question_id, str)
                or not _IDENTIFIER.fullmatch(question_id)
                or question_id in fields_by_question):
            return None, False
        fields_by_question[question_id] = field
    if set(by_question) != set(fields_by_question):
        return None, False

    canonical = []
    for question_id in sorted(by_question):
        row = by_question[question_id]
        field = fields_by_question[question_id]
        if "field_id" in row and row["field_id"] != field.get("field_id"):
            return None, False
        targets = {key: sorted(row[key]) for key in _MAPPING_TARGET_KEYS}
        resolved = None
        if pass_result and field.get("required") is True:
            if not any(targets.values()):
                return None, False
            resolved = _resolve_required_targets(
                store, targets, profile, application, cache,
            )
            if resolved is None:
                return None, False
        entry = {
            "question_id": question_id,
            "question": " ".join(row["question"].split()),
            "targets": targets,
        }
        if resolved is not None:
            entry["resolved"] = resolved
        canonical.append(entry)
    return canonical, True


def _latest_workday_dynamic_review(store, profile_id: str, application_id: str,
                                   application: Mapping):
    """Read only the newest durable review; never fall back past a refresh."""
    row, route = _application_route(store, profile_id, application_id)
    if route.get("provider") != "workday":
        return None
    frozen = _frozen_review_input(store, profile_id, application_id, row, route)
    current_input_fingerprint = _input_fingerprint(frozen)
    from workers.application_form_review import FormReviewError, _existing_result

    with store.engine.connect() as connection:
        latest_order = [
            m.operations.c.params["admitted_at"].as_string().desc().nullslast(),
            m.operations.c.updated_at.desc(),
            m.operations.c.id.desc(),
        ]
        operations = list(connection.execute(select(m.operations).where(
            m.operations.c.kind == _FORM_REVIEW_KIND,
            m.operations.c.entity_id == application_id,
            m.operations.c.params["profile_id"].as_string() == profile_id,
        ).order_by(*latest_order).limit(1)).mappings())
        if not operations:
            return {"state": "IDLE", "analysis": None, "input_current": True}
        operation = operations[0]
        params = operation["params"] if isinstance(operation["params"], Mapping) else {}
        receipt_count = connection.execute(select(func.count()).select_from(m.audit).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == _FORM_REVIEW_KIND,
            m.audit.c.payload["operation_id"].as_string() == operation["id"],
        )).scalar_one()
        if receipt_count > 1:
            raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
        try:
            receipt = _existing_result(
                connection, application_id, operation["id"],
                params.get("request_id"), params.get("input_fingerprint"),
            )
        except FormReviewError:
            raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"}) from None
        analysis = receipt.get("analysis") if receipt is not None else None
        receipt_timestamp = connection.execute(select(
            m.audit.c.timestamp,
        ).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == _FORM_REVIEW_KIND,
            m.audit.c.payload["operation_id"].as_string() == operation["id"],
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    _supporting, supporting_problem = _supporting_context(
        store, profile_id, application_id, None,
        reference_timestamp=receipt_timestamp,
    )
    return {
        "state": operation["state"],
        "analysis": analysis,
        "input_current": params.get("input_fingerprint") == current_input_fingerprint,
        "supporting_problem": supporting_problem,
    }


def _workday_dynamic_fields(envelope: Mapping) -> list[dict] | None:
    """Adapt the validated value-free envelope to the existing public DTO."""
    fields = envelope.get("fields")
    if not isinstance(fields, list) or not fields or len(fields) > _MAX_FIELDS:
        return None
    projected = []
    for item in fields:
        if not isinstance(item, Mapping):
            return None
        field_id = item.get("id") or item.get("name")
        field_type = _workday_field_type(item.get("type"))
        required = item.get("required")
        conditional = item.get("conditional")
        conditional_on = item.get("conditional_on")
        repeatable = item.get("repeatable")
        # The strict envelope contains structural identity only. It carries no
        # answer values, labels, options, or authorization to fill a field.
        if (not isinstance(field_id, str) or not _IDENTIFIER.fullmatch(field_id)
                or field_type is None or type(required) is not bool
                or (conditional is not None and type(conditional) is not bool)
                or (conditional_on is not None and (
                    not isinstance(conditional_on, str)
                    or not _IDENTIFIER.fullmatch(conditional_on)))
                or (repeatable is not None and type(repeatable) is not bool)):
            return None
        projected.append({
            "id": field_id,
            "label": "Workday question requires manual review",
            "type": field_type,
            "required": required,
            "visible": True,
            "depends_on": conditional_on,
            "options": [],
            "repeatable": repeatable is True,
            "supported": False,
            "sensitive": True,
            "manual_review_required": True,
        })
    return projected


def create_dynamic_application_fields_router(store) -> APIRouter:
    """Expose current field metadata only; this router has no write operations."""
    router = APIRouter()

    @router.get("/profiles/{profile_id}/applications/{application_id}/dynamic-fields")
    def get_dynamic_application_fields(profile_id: str, application_id: str,
                                       expected_fingerprint: str | None = None):
        if expected_fingerprint is not None and not _FINGERPRINT.fullmatch(expected_fingerprint):
            raise HTTPException(422, {"code": "INVALID_EXPECTED_FINGERPRINT"})
        try:
            application = store.application(application_id)
            if application.get("profile_id") != profile_id:
                raise NoResultFound("Application is not owned by this profile")
            current_profile = store.profile(profile_id)
        except NoResultFound:
            raise HTTPException(404, {"code": "APPLICATION_NOT_FOUND"}) from None

        with store.engine.connect() as connection:
            provider = connection.execute(select(m.routes.c.provider).where(
                m.routes.c.id == application.get("route_id"),
            )).scalar_one_or_none()
        if provider == "workday":
            current = _latest_workday_dynamic_review(
                store, profile_id, application_id, application)
            if not current["input_current"]:
                raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
            if current.get("supporting_problem") is not None:
                raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
            if current["state"] != "COMPLETED" or not isinstance(current["analysis"], Mapping):
                if expected_fingerprint is not None:
                    raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
                return {
                    "profile_id": profile_id,
                    "application_id": application_id,
                    "fingerprint": None,
                    "status": "REVIEW_REQUIRED",
                    "fields": [],
                }
            dynamic_review = current["analysis"].get("dynamic_review")
            from services.applications.workday_dynamic_review import (
                validate_workday_dynamic_review,
            )
            envelope = validate_workday_dynamic_review(dynamic_review)
            fields = _workday_dynamic_fields(envelope) if envelope is not None else None
            if fields is None:
                if expected_fingerprint is not None:
                    raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
                return {
                    "profile_id": profile_id,
                    "application_id": application_id,
                    "fingerprint": None,
                    "status": "REVIEW_REQUIRED",
                    "fields": [],
                }
            fingerprint = envelope["fingerprint"]
            if expected_fingerprint is not None and expected_fingerprint != fingerprint:
                raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
            return {
                "profile_id": profile_id,
                "application_id": application_id,
                "fingerprint": fingerprint,
                "status": "REVIEW_REQUIRED",
                "fields": fields,
                "optional_sections": [],
                "repeatable_groups": [],
            }

        try:
            report = latest_preflight(store, application_id)
        except (AttributeError, TypeError):
            # A corrupted or legacy non-object audit payload cannot be spread
            # into the preflight mapping; treat it as unavailable review data.
            report = None
        if not isinstance(report, Mapping):
            return {
                "profile_id": profile_id,
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            }

        # Historical preflight metadata remains readable from the audit, but a
        # field snapshot for an older application/profile revision is never a
        # current public result.
        if report.get("is_current") is not True:
            raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
        supporting_context, supporting_problem = _supporting_context(
            store, profile_id, application_id, report,
        )
        if supporting_problem is not None:
            raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
        if report.get("reason") in _BLOCKED_PREFLIGHT_REASONS:
            return {
                "profile_id": profile_id,
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            }

        snapshot = _snapshot(report)
        fingerprint = snapshot["metadata_fingerprint"]
        if (not isinstance(fingerprint, str)
                or not _FINGERPRINT.fullmatch(fingerprint)
                or snapshot["profile_version"] != application.get("profile_version")
                or snapshot["document_version"] != application.get("document_version")
                or snapshot["route_id"] != application.get("route_id")
                or current_profile.get("version") != application.get("profile_version")):
            raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
        fields = _fields(report)
        result = report.get("result")
        snapshot_metadata, snapshot_valid = _validated_dynamic_snapshot(report)
        stored_mappings, mappings_valid = _validated_required_mappings(
            store, application, current_profile, report, snapshot_metadata,
        )
        if (not snapshot_valid or not mappings_valid or fields is None
                or not isinstance(result, str)
                or result not in {"PASS", "FAIL", "UNKNOWN"}):
            return {
                "profile_id": profile_id,
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            }
        optional_sections = _sections(report, fields)
        repeatable_groups = _repeatable_groups(fields)
        if optional_sections is None or repeatable_groups is None:
            return {
                "profile_id": profile_id,
                "application_id": application_id,
                "fingerprint": None,
                "status": "REVIEW_REQUIRED",
                "fields": [],
            }
        current_fingerprint = _field_fingerprint(
            profile_id, application_id, application, snapshot, fields,
            optional_sections, repeatable_groups,
            form_revision=(
                snapshot_metadata["scope"]["revision"]
                if snapshot_metadata is not None else None
            ),
            supporting_context=supporting_context,
            stored_mappings=stored_mappings,
        )
        if expected_fingerprint is not None and expected_fingerprint != current_fingerprint:
            raise HTTPException(409, {"code": "DYNAMIC_FIELDS_STALE"})
        body = {
            "profile_id": profile_id,
            "application_id": application_id,
            "fingerprint": current_fingerprint,
            "fields": fields,
            "optional_sections": optional_sections,
            "repeatable_groups": repeatable_groups,
        }
        if result != "PASS":
            body["status"] = "REVIEW_REQUIRED"
        return body

    return router
