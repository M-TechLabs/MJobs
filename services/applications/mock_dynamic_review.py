"""Explicit, value-free review of observed conditional MOCK dropdowns.

Observation is not consent. Existing rehearsal receipts bind a human review to
the complete dry-run input identity; no receipt here authorizes submission.
"""
import hashlib
import json
import re

from sqlalchemy import select

from packages.persistence import models as m
from services.applications.answer_review_gate import active_application_answer_reviews
from services.applications.mock_answer_bindings import (
    MOCK_ANSWER_SLOTS, _eligible_fact, bind_mock_answer_slots,
    review_approves_answer, same_mock_question,
)
from services.applications.rehearsal_store import (
    RehearsalStoreError, acknowledge_application_rehearsal, get_application_rehearsal,
)
from services.applications.preflight import latest_preflight
from services.applications.run_requests import current_input_snapshot

ACTION = "MOCK_DYNAMIC_FIELDS_OBSERVED"
SHAPE_REVIEW_ACTION = "MOCK_DYNAMIC_SHAPE_REVIEWED"
SHAPE_REVIEW_VERSION = 1
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_FINGERPRINT = re.compile(r"[a-f0-9]{64}\Z")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False).encode()).hexdigest()


def _shape_fingerprint(profile_id, application_id, profile_version, context,
                       metadata_fingerprint, details):
    return _digest({"purpose": "MOCK_DYNAMIC_SHAPE_REVIEW_V1",
                    "profile_id": profile_id, "application_id": application_id,
                    "profile_version": profile_version, "context": context,
                    "metadata_fingerprint": metadata_fingerprint, "shape": details})


def _shape_observations(controls):
    """Return bounded, value-free OPTIONAL/REPEAT descriptors or fail closed."""
    if not isinstance(controls, list) or len(controls) > 20:
        return None
    shapes, seen = [], set()
    for control in controls:
        if not isinstance(control, dict):
            return None
        key = control.get("question_id")
        if not isinstance(key, str) or not _ID.fullmatch(key) or key in seen:
            return None
        seen.add(key)
        optional, repeatable = control.get("optional", False), control.get("repeatable", False)
        if type(optional) is not bool or type(repeatable) is not bool:
            return None
        if optional and repeatable:
            return None
        if optional or repeatable:
            name = "repeatable_group" if repeatable else "optional_section_id"
            group = control.get(name)
            if not isinstance(group, str) or not _ID.fullmatch(group):
                return None
            shapes.append({"question_id": key, "kind": "REPEAT" if repeatable else "OPTIONAL",
                           "group": group})
    return shapes


def _shape_choice_details(profile, preflight, controls, approvals=()):
    """Project only known, unique row slots into a value-free manual choice."""
    if (not isinstance(preflight, dict) or not isinstance(controls, list)
            or not 1 <= len(controls) <= 20):
        return None
    shapes = _shape_observations(controls)
    if shapes is None or not shapes:
        return None
    mappings = preflight.get("mappings")
    if not isinstance(mappings, list):
        return None
    bindings = bind_mock_answer_slots(profile.get("answers", []), approvals)
    candidates = []
    seen_answers = set()
    seen_control_ids, seen_control_names = set(), set()
    for control in controls:
        if not isinstance(control, dict) or not (control.get("optional") or control.get("repeatable")):
            continue
        if (control.get("visible") is not True
                or type(control.get("required")) is not bool
                or not isinstance(control.get("id"), str) or not _ID.fullmatch(control["id"])
                or not isinstance(control.get("name"), str) or not _ID.fullmatch(control["name"])
                or control.get("tag") != "select" or control.get("input_type") != "select-one"
                or control.get("conditional") is not True):
            return None
        if control["id"] in seen_control_ids or control["name"] in seen_control_names:
            return None
        seen_control_ids.add(control["id"])
        seen_control_names.add(control["name"])
        qid = control.get("question_id")
        matches = [row for row in mappings if isinstance(row, dict) and row.get("question_id") == qid]
        if len(matches) != 1:
            return None
        row = matches[0]
        condition = row.get("condition")
        if (row.get("supported") is not True or row.get("sensitivity") != "STANDARD"
                or row.get("ambiguous") is not False or row.get("type") != "select"
                or row.get("manual_review_required") is not False
                or not isinstance(condition, dict) or set(condition) != {"question_id", "equals"}
                or condition.get("question_id") not in bindings
                or bindings[condition["question_id"]].text != condition["equals"]
                or any(row.get(name) for name in ("fact_ids", "profile_paths", "document_kinds", "application_context"))
                or not isinstance(row.get("answer_ids"), list) or len(row["answer_ids"]) != 1):
            return None
        if (control.get("optional") is True
                and (row.get("optional") is not True
                     or not isinstance(row.get("optional_sections"), list)
                     or control.get("optional_section_id") not in row["optional_sections"])):
            return None
        if (control.get("repeatable") is True
                and (row.get("repeatable") is not True
                     or row.get("repeatable_group") != control.get("repeatable_group")
                     or type(row.get("repeatable_min_rows")) is not int
                     or type(row.get("repeatable_max_rows")) is not int
                     or type(row.get("repeatable_group_required")) is not bool
                     or type(row.get("repeatable_group_visible")) is not bool)):
            return None
        answer_id = row["answer_ids"][0]
        if not isinstance(answer_id, str) or not _ID.fullmatch(answer_id):
            return None
        answers = [answer for answer in profile.get("answers", [])
                   if isinstance(answer, dict) and answer.get("id") == answer_id]
        answer = answers[0] if len(answers) == 1 else {}
        fact = _eligible_fact(answer)
        answer_question = answer.get("question")
        if not isinstance(answer_question, str):
            answer_question = MOCK_ANSWER_SLOTS.get(answer_id)
        if (answer_id in seen_answers or fact is None
                or not isinstance(answer_question, str)
                or not same_mock_question(answer_question, row.get("question", ""))
                or not review_approves_answer(
                    approvals, row.get("question"), fact.text, answer_id=answer_id,
                    answer=answer)
                or not isinstance(row.get("options"), list)
                or fact.text not in row["options"]):
            return None
        seen_answers.add(answer_id)
        candidates.append({"question_id": qid, "answer_id": answer_id,
                           "control_id": control["id"], "control_name": control["name"],
                           "tag": control["tag"], "input_type": control["input_type"],
                           "required": control["required"], "visible": control["visible"],
                           "conditional": control["conditional"],
                           "optional": control.get("optional") is True,
                           "repeatable": control.get("repeatable") is True})
    optional_sections, repeatable_groups = [], []
    slot_by_id = {slot["question_id"]: slot for slot in candidates}
    for control in controls:
        if not isinstance(control, dict):
            return None
        qid = control.get("question_id")
        if not isinstance(qid, str) or qid not in slot_by_id:
            if control.get("optional") is True or control.get("repeatable") is True:
                return None
            continue
        slot = {key: slot_by_id[qid][key] for key in
                ("question_id", "answer_id", "control_id", "control_name", "tag",
                 "input_type", "required", "visible", "conditional", "optional", "repeatable")}
        if control.get("optional") is True:
            group = control.get("optional_section_id")
            if (not isinstance(group, str) or not _ID.fullmatch(group)
                    or control.get("visible") is not True):
                return None
            entry = next((item for item in optional_sections if item["id"] == group), None)
            if entry is None:
                entry = {"id": group, "visible": True, "slots": []}
                optional_sections.append(entry)
            entry["slots"].append(slot)
        elif control.get("repeatable") is True:
            group, row_id, order = (control.get("repeatable_group"),
                                   control.get("repeatable_row_id"),
                                   control.get("repeatable_row_order"))
            if (not isinstance(group, str) or not _ID.fullmatch(group)
                    or not isinstance(row_id, str) or not _ID.fullmatch(row_id)
                    or type(order) is not int or order not in (0, 1)):
                return None
            entry = next((item for item in repeatable_groups if item["id"] == group), None)
            if entry is None:
                entry = {"id": group, "rows": []}
                repeatable_groups.append(entry)
            row = next((item for item in entry["rows"] if item["id"] == row_id), None)
            if row is None:
                row = {"id": row_id, "order": order, "slots": []}
                entry["rows"].append(row)
            elif row["order"] != order:
                return None
            row["slots"].append(slot)
    for section in optional_sections:
        section["slots"] = sorted(section["slots"], key=lambda item: item["question_id"])
    for entry in repeatable_groups:
        ordered = sorted(entry["rows"], key=lambda row: row["order"])
        group_fields = [row for row in mappings if isinstance(row, dict)
                        and row.get("repeatable") is True
                        and row.get("repeatable_group") == entry["id"]]
        if not group_fields:
            return None
        minimum = min(row["repeatable_min_rows"] for row in group_fields)
        maximum = min(2, min(row["repeatable_max_rows"] for row in group_fields))
        if (len(ordered) > 2 or [row["order"] for row in ordered] != list(range(len(ordered)))
                or len({row["id"] for row in ordered}) != len(ordered)
                or len(ordered) < minimum or len(ordered) > maximum
                or any(row["repeatable_min_rows"] != minimum
                       or min(2, row["repeatable_max_rows"]) != maximum
                       or row["repeatable_group_visible"] is not True for row in group_fields)):
            return None
        for row in ordered:
            row["slots"] = sorted(row["slots"], key=lambda item: item["question_id"])
        entry.update({"rows": ordered, "minimum_rows": minimum,
                      "maximum_rows": maximum,
                      "required": any(row["repeatable_group_required"] for row in group_fields)})
    if sum(len(group["rows"]) for group in repeatable_groups) > 2:
        return None
    return {"version": SHAPE_REVIEW_VERSION,
            "optional_sections": sorted(optional_sections, key=lambda item: item["id"]),
            "repeatable_groups": sorted(repeatable_groups, key=lambda item: item["id"])}


def _shape_candidate(profile_id, application_id, profile_version, context,
                     metadata_fingerprint, details):
    """Build the exact value-free candidate shared by preview and receipt matching."""
    if (not isinstance(details, dict)
            or set(details) != {"version", "optional_sections", "repeatable_groups"}
            or type(details.get("version")) is not int
            or details["version"] != SHAPE_REVIEW_VERSION
            or not isinstance(details.get("optional_sections"), list)
            or not isinstance(details.get("repeatable_groups"), list)):
        return None
    return {"version": SHAPE_REVIEW_VERSION,
            "fingerprint": _shape_fingerprint(profile_id, application_id, profile_version,
                                               context, metadata_fingerprint, details),
            "optional_sections": details["optional_sections"],
            "repeatable_groups": details["repeatable_groups"]}


def _valid_shape_candidate(candidate):
    if (not isinstance(candidate, dict)
            or set(candidate) != {"version", "fingerprint", "optional_sections", "repeatable_groups"}
            or type(candidate.get("version")) is not int
            or candidate["version"] != SHAPE_REVIEW_VERSION
            or not isinstance(candidate.get("fingerprint"), str)
            or not _FINGERPRINT.fullmatch(candidate["fingerprint"])
            or not isinstance(candidate.get("optional_sections"), list)
            or not isinstance(candidate.get("repeatable_groups"), list)):
        return False
    for section in candidate["optional_sections"]:
        if (not isinstance(section, dict) or not isinstance(section.get("id"), str)
                or not _ID.fullmatch(section["id"])):
            return False
    for group in candidate["repeatable_groups"]:
        rows = group.get("rows") if isinstance(group, dict) else None
        if (not isinstance(group, dict) or not isinstance(group.get("id"), str)
                or not _ID.fullmatch(group["id"])
                or not isinstance(rows, list)
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                       or not _ID.fullmatch(row["id"]) for row in rows)
                or type(group.get("minimum_rows")) is not int
                or type(group.get("maximum_rows")) is not int
                or type(group.get("required")) is not bool):
            return False
    return True


def _shape_control_projection(controls):
    """Retain only bounded form structure needed to rederive a shape choice."""
    if not isinstance(controls, list) or len(controls) > 20:
        return None
    keys = ("question_id", "id", "name", "tag", "input_type", "required",
            "repeatable", "repeatable_group", "repeatable_row_id",
            "repeatable_row_order", "optional", "optional_section_id",
            "visible", "conditional")
    projected = []
    for control in controls:
        if not isinstance(control, dict):
            return None
        projected.append({key: control.get(key) for key in keys})
    return projected


def _context(store, profile_id, application_id):
    with store.engine.connect() as connection:
        application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id)).mappings().one_or_none()
        if application is None:
            raise RehearsalStoreError("APPLICATION_NOT_FOUND")
        if application["target"] != "MOCK":
            raise RehearsalStoreError("MOCK_DYNAMIC_TARGET_UNSUPPORTED")
        store.assert_workspace_mode("FIXTURE")
        snapshot = current_input_snapshot(connection, application, submit=False)
    profile = store.profile(profile_id)
    return application, snapshot, profile


def _snapshot_integrity_ok(snapshot, preflight):
    """Check the producer's version, freshness binding, and digest before trusting typed authority.

    The producer in preflight.build_dynamic_form_snapshot sets schema_version to 1, copies the
    upstream metadata fingerprint, and hashes the snapshot without snapshot_fingerprint using the
    same canonical JSON encoding recomputed here.
    """
    if type(snapshot.get("schema_version")) is not int or snapshot.get("schema_version") != 1:
        return False
    metadata_fingerprint = preflight.get("metadata_fingerprint")
    if (not isinstance(metadata_fingerprint, str) or not _FINGERPRINT.fullmatch(metadata_fingerprint)
            or snapshot.get("fingerprint") != metadata_fingerprint):
        return False
    digest = snapshot.get("snapshot_fingerprint")
    if not isinstance(digest, str) or not _FINGERPRINT.fullmatch(digest):
        return False
    canonical = {key: value for key, value in snapshot.items() if key != "snapshot_fingerprint"}
    try:
        encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError):
        return False
    return hashlib.sha256(encoded).hexdigest() == digest


def _shape_authority(preflight):
    """Join the safe persisted answer IDs to the current value-free form projection."""
    if not isinstance(preflight, dict):
        return None
    mappings = preflight.get("mappings")
    snapshot = preflight.get("dynamic_form_metadata")
    if isinstance(snapshot, dict) and not _snapshot_integrity_ok(snapshot, preflight):
        return None
    fields = snapshot.get("fields") if isinstance(snapshot, dict) else None
    groups = snapshot.get("repeatable_groups", []) if isinstance(snapshot, dict) else None
    if not isinstance(mappings, list) or not isinstance(fields, list) or not isinstance(groups, list):
        return None
    field_by_id = {}
    for field in fields:
        if not isinstance(field, dict):
            return None
        field_id = field.get("field_id")
        if not isinstance(field_id, str) or not _ID.fullmatch(field_id) or field_id in field_by_id:
            return None
        field_by_id[field_id] = field
    group_by_field = {}
    seen_group_ids = set()
    for group in groups:
        if not isinstance(group, dict):
            return None
        group_id = group.get("group_id")
        field_ids = group.get("field_ids")
        minimum = group.get("minimum_rows")
        maximum = group.get("maximum_rows")
        required = group.get("required")
        visible = group.get("visible")
        if (not isinstance(group_id, str) or not _ID.fullmatch(group_id)
                or group_id in seen_group_ids
                or not isinstance(field_ids, list) or not field_ids
                or any(not isinstance(item, str) or not _ID.fullmatch(item) for item in field_ids)):
            return None
        if len(set(field_ids)) != len(field_ids):
            return None
        if any(field_id not in field_by_id for field_id in field_ids):
            return None
        if (type(minimum) is not int or type(maximum) is not int
                or minimum < 0 or maximum < minimum or maximum > 20
                or type(required) is not bool or type(visible) is not bool):
            return None
        seen_group_ids.add(group_id)
        for field_id in field_ids:
            if field_id in group_by_field:
                return None
            group_by_field[field_id] = {
                "repeatable_group": group_id,
                "repeatable_min_rows": minimum,
                "repeatable_max_rows": maximum,
                "repeatable_group_required": required,
                "repeatable_group_visible": visible,
            }
    result = []
    for field in fields:
        if not isinstance(field, dict):
            return None
        field_id = field.get("field_id")
        if not isinstance(field_id, str) or not _ID.fullmatch(field_id):
            return None
        qid = field.get("question_id")
        matched = [row for row in mappings if isinstance(row, dict) and row.get("question_id") == qid]
        if len(matched) != 1:
            return None
        row = matched[0]
        projected = {**row,
            "condition": field.get("condition"), "options": field.get("options"),
            "optional": field.get("optional"), "optional_sections": field.get("optional_sections"),
            "repeatable": field.get("repeatable"), "repeatable_group": field.get("repeatable_group"),
            "type": field.get("type"), "supported": field.get("supported"),
            "sensitivity": field.get("sensitivity"), "ambiguous": field.get("ambiguous"),
            "manual_review_required": field.get("manual_review_required"),
        }
        group_binding = group_by_field.get(field_id)
        if field.get("repeatable") is True:
            if (group_binding is None
                    or field.get("repeatable_group") != group_binding["repeatable_group"]
                    or field.get("repeatable_min_rows") != group_binding["repeatable_min_rows"]
                    or field.get("repeatable_max_rows") != group_binding["repeatable_max_rows"]):
                return None
            projected = {**projected, **group_binding}
        elif group_binding is not None:
            return None
        result.append(projected)
    return {**preflight, "mappings": result}


def _fields(profile, preflight, controls, approvals=()):
    """Only exact known, non-sensitive conditional single-select controls qualify."""
    if (not isinstance(preflight, dict) or not isinstance(controls, list)
            or not 1 <= len(controls) <= 20):
        return None
    mappings = preflight.get("mappings", [])
    bindings = bind_mock_answer_slots(profile.get("answers", []), approvals)
    result, seen = [], set()
    for control in controls:
        if not isinstance(control, dict):
            return None
        key = control.get("question_id")
        if not isinstance(key, str) or not _ID.fullmatch(key) or key in seen:
            return None
        seen.add(key)
        matches = [row for row in mappings if row.get("question_id") == key]
        if len(matches) != 1:
            return None
        row = matches[0]
        condition = row.get("condition")
        if (control.get("tag") != "select" or control.get("input_type") != "select-one"
                or control.get("required") is not True or control.get("repeatable") is not False
                or control.get("optional", False) is not False
                or row.get("supported") is not True or row.get("sensitivity") != "STANDARD"
                or row.get("ambiguous") is not False or row.get("type") != "select"
                or row.get("manual_review_required") is not False
                or not isinstance(condition, dict) or set(condition) != {"question_id", "equals"}
                or condition["question_id"] not in bindings
                or bindings[condition["question_id"]].text != condition["equals"]
                or any(row.get(name) for name in ("fact_ids", "profile_paths", "document_kinds", "application_context"))
                or len(row.get("answer_ids", [])) != 1):
            return None
        options = control.get("options")
        if (not isinstance(options, list) or not 1 <= len(options) <= 100
                or any(not isinstance(item, dict) or set(item) != {"label", "value"}
                       or any(not isinstance(item[k], str) or not item[k].strip() or len(item[k]) > 500
                              for k in ("label", "value")) for item in options)
                or len({item["label"] for item in options}) != len(options)
                or len({item["value"] for item in options}) != len(options)
                or [item["label"] for item in options] != row.get("options")
                or control.get("label") != row.get("question")
                or any(not isinstance(control.get(name), str) or not _ID.fullmatch(control[name])
                       for name in ("id", "name"))):
            return None
        result.append({"question_id": key, "label": row["question"],
            "answer_id": row["answer_ids"][0], "condition": condition,
            "control_id": control["id"], "control_name": control["name"], "options": options})
    return result


def observe(store, application_id, preflight, controls):
    if not isinstance(preflight, dict):
        raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_INVALID")
    application = store.application(application_id)
    profile_id = application["profile_id"]
    application, context, profile = _context(store, profile_id, application_id)
    metadata_fingerprint = preflight.get("metadata_fingerprint")
    reviews = (active_application_answer_reviews(
        store, profile_id, application_id, profile=profile,
        application=application, form_fingerprint=metadata_fingerprint,
    ) if isinstance(metadata_fingerprint, str) and _FINGERPRINT.fullmatch(metadata_fingerprint) else [])
    conditional_controls = [control for control in controls
                            if isinstance(control, dict)
                            and control.get("optional") is not True
                            and control.get("repeatable") is not True]
    fields = (_fields(profile, preflight, conditional_controls,
                      reviews)
              if conditional_controls else None)
    shapes = _shape_observations(controls)
    shape_controls = _shape_control_projection(controls)
    if shapes is None or shape_controls is None:
        raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_INVALID")
    payload = {"version": 1, "context": context,
               "metadata_fingerprint": preflight.get("metadata_fingerprint"),
               "fields": fields, "shapes": shapes,
               "shape_controls": shape_controls,
               "submission_enabled": False}
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        current_application = connection.execute(select(m.applications).where(
            m.applications.c.id == application_id,
            m.applications.c.profile_id == profile_id,
        ).with_for_update()).mappings().one_or_none()
        current_preflight = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == "APPLICATION_QUESTION_PREFLIGHT",
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
        current_profile_version = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile_id,
        ).with_for_update()).scalar_one_or_none()
        fingerprint = preflight.get("metadata_fingerprint")
        if (current_application is None or not isinstance(current_preflight, dict)
                or not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint)
                or current_preflight.get("metadata_fingerprint") != fingerprint
                or current_preflight.get("profile_version") != current_application["profile_version"]
                or current_preflight.get("document_version") != current_application["document_version"]
                or current_preflight.get("route_id") != current_application["route_id"]
                or current_profile_version != current_application["profile_version"]
                or current_input_snapshot(connection, current_application, submit=False) != context):
            raise RehearsalStoreError("MOCK_DYNAMIC_INPUTS_CHANGED")
        store._audit(connection, application_id, ACTION, payload)
    return read(store, profile_id, application_id)


def preview(store, profile_id, application_id):
    application, context, profile = _context(store, profile_id, application_id)
    current_preflight = latest_preflight(store, application_id)
    current_metadata_fingerprint = (
        current_preflight.get("metadata_fingerprint")
        if isinstance(current_preflight, dict) and current_preflight.get("is_current") is True
        and isinstance(current_preflight.get("metadata_fingerprint"), str)
        and _FINGERPRINT.fullmatch(current_preflight["metadata_fingerprint"])
        else None
    )
    approvals = (active_application_answer_reviews(
        store, profile_id, application_id, profile=profile,
        application=application, form_fingerprint=current_metadata_fingerprint,
    ) if current_metadata_fingerprint is not None else [])
    with store.engine.connect() as connection:
        observation = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id, m.audit.c.action == ACTION
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc()).limit(1)).scalar_one_or_none()
    fields, blockers, observations = [], [], []
    if current_metadata_fingerprint is None:
        blockers.append("MOCK_DYNAMIC_INPUTS_CHANGED")
    elif observation is None:
        blockers.append("NO_OBSERVED_CONDITIONAL_FIELDS")
    elif (observation.get("context") != context
          or profile["version"] != application["profile_version"]):
        blockers.append("MOCK_DYNAMIC_INPUTS_CHANGED")
    elif observation.get("metadata_fingerprint") != current_metadata_fingerprint:
        blockers.append("MOCK_DYNAMIC_INPUTS_CHANGED")
    elif not observation.get("fields"):
        blockers.append("MOCK_DYNAMIC_FIELDS_UNSUPPORTED")
        shapes = observation.get("shapes")
        observations = shapes if isinstance(shapes, list) else []
    else:
        shapes = observation.get("shapes")
        observations = shapes if isinstance(shapes, list) else []
        for field in observation["fields"]:
            answers = [row for row in profile.get("answers", []) if row.get("id") == field["answer_id"]]
            answer = answers[0] if len(answers) == 1 else {}
            fact = _eligible_fact(answer)
            if (fact is None or not isinstance(answer.get("question"), str)
                    or not same_mock_question(answer["question"], field["label"])
                or not review_approves_answer(
                    approvals, field["label"], fact.text,
                    answer_id=field["answer_id"], answer=answer)
                    or fact.text not in [item["label"] for item in field["options"]]):
                blockers.append("MOCK_DYNAMIC_APPROVED_ANSWER_REQUIRED")
                value = None
            else:
                value = fact.text
            fields.append({**field, "value": value})
    shape_choice = None
    if (isinstance(observation, dict) and observation.get("context") == context
            and observation.get("metadata_fingerprint") == current_metadata_fingerprint):
        details = _shape_choice_details(profile, _shape_authority(current_preflight),
                                         observation.get("shape_controls"), approvals)
        if details is not None:
            shape_choice = _shape_candidate(profile_id, application_id, profile["version"],
                                             context, current_metadata_fingerprint, details)
    fingerprint = _digest({"purpose": "MOCK_DYNAMIC_DRY_RUN_V1", "observation": observation,
                           "current_inputs": context, "current_profile_version": profile["version"],
                           "blockers": blockers})
    return {"profile_id": profile_id, "application_id": application_id,
            "profile_version": profile["version"], "route_id": application["route_id"],
            "fingerprint": fingerprint, "ready": not blockers, "fields": fields,
            "observations": observations,
            "shape_choice": shape_choice,
            "latest_shape_review": _latest_shape_review(store, profile_id, application_id, shape_choice),
            "blockers": blockers, "submission_enabled": False}


def _normalize_shape_choice(choice, candidate):
    if (not isinstance(choice, dict) or set(choice) !=
            {"version", "optional_sections", "repeatable_groups"}
            or type(choice.get("version")) is not int
            or choice.get("version") != SHAPE_REVIEW_VERSION
            or not isinstance(choice.get("optional_sections"), list)
            or not isinstance(choice.get("repeatable_groups"), list)):
        return None
    sections = [item.get("id") for item in candidate["optional_sections"]]
    selected_sections = choice["optional_sections"]
    if (len(selected_sections) > len(sections)
            or any(not isinstance(item, str) or item not in sections for item in selected_sections)
            or len(set(selected_sections)) != len(selected_sections)
            or selected_sections != [item for item in sections if item in set(selected_sections)]):
        return None
    groups = [item["id"] for item in candidate["repeatable_groups"]]
    selected_groups = choice["repeatable_groups"]
    required_groups = {item["id"] for item in candidate["repeatable_groups"]
                       if item["minimum_rows"] > 0 or item["required"]}
    if (len(selected_groups) > len(groups)
            or any(not isinstance(item, dict) or set(item) != {"id", "row_ids"}
                   or item.get("id") not in groups or not isinstance(item.get("row_ids"), list)
                   for item in selected_groups)
            or len({item["id"] for item in selected_groups}) != len(selected_groups)
            or [item["id"] for item in selected_groups] !=
               [item for item in groups if item in {row["id"] for row in selected_groups}]):
        return None
    if not required_groups.issubset({item["id"] for item in selected_groups}):
        return None
    normalized_groups = []
    for selected in selected_groups:
        source = next(item for item in candidate["repeatable_groups"] if item["id"] == selected["id"])
        row_ids = [row["id"] for row in source["rows"]]
        requested = selected["row_ids"]
        if (len(requested) < source["minimum_rows"]
                or len(requested) > min(2, len(row_ids))
                or requested != row_ids[:len(requested)]):
            return None
        normalized_groups.append({"id": selected["id"], "row_ids": list(requested)})
    if sum(len(group["row_ids"]) for group in normalized_groups) > 2:
        return None
    return {"version": SHAPE_REVIEW_VERSION,
            "optional_sections": list(selected_sections),
            "repeatable_groups": normalized_groups}


def _typed_shape_choice(selection, candidate):
    selected_sections = set(selection["optional_sections"])
    rows_by_group = {group["id"]: set(group["row_ids"])
                     for group in selection["repeatable_groups"]}
    return {"version": SHAPE_REVIEW_VERSION, "fingerprint": candidate["fingerprint"],
            "optional_sections": [section for section in candidate["optional_sections"]
                                  if section["id"] in selected_sections],
            "repeatable_groups": [
                {**group, "rows": [row for row in group["rows"]
                                    if row["id"] in rows_by_group[group["id"]]]}
                for group in candidate["repeatable_groups"]
            ]}


def _latest_shape_review(store, profile_id, application_id, candidate):
    if not _valid_shape_candidate(candidate):
        return None
    with store.engine.connect() as connection:
        rows = list(connection.execute(select(m.audit.c.payload, m.audit.c.timestamp).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == SHAPE_REVIEW_ACTION,
        ).order_by(m.audit.c.timestamp.desc(), m.audit.c.id.desc())).mappings())
    expected_keys = {"version", "profile_id", "application_id", "request_id",
                     "shape_fingerprint", "choice", "acknowledged", "submission_enabled"}
    for row in rows:
        payload = row["payload"]
        if not isinstance(payload, dict) or set(payload) != expected_keys:
            return None
        if (type(payload.get("version")) is not int or payload["version"] != SHAPE_REVIEW_VERSION
                or payload.get("profile_id") != profile_id
                or payload.get("application_id") != application_id
                or payload.get("acknowledged") is not True
                or payload.get("submission_enabled") is not False
                or not isinstance(payload.get("request_id"), str)
                or not _REQUEST_ID.fullmatch(payload["request_id"])
                or not isinstance(payload.get("shape_fingerprint"), str)
                or not _FINGERPRINT.fullmatch(payload["shape_fingerprint"])):
            return None
        choice = payload.get("choice")
        if (not isinstance(choice, dict)
                or set(choice) != {"version", "fingerprint", "optional_sections", "repeatable_groups"}
                or type(choice.get("version")) is not int or choice["version"] != SHAPE_REVIEW_VERSION
                or not isinstance(choice.get("fingerprint"), str)
                or not _FINGERPRINT.fullmatch(choice["fingerprint"])
                or payload["shape_fingerprint"] != choice["fingerprint"]):
            return None
        sections, groups = choice.get("optional_sections"), choice.get("repeatable_groups")
        if not isinstance(sections, list) or not isinstance(groups, list):
            return None
        if any(not isinstance(section, dict) or not isinstance(section.get("id"), str)
               for section in sections):
            return None
        if any(not isinstance(group, dict) or not isinstance(group.get("id"), str)
               or not isinstance(group.get("rows"), list)
               or any(not isinstance(item, dict) or not isinstance(item.get("id"), str)
                      for item in group["rows"]) for group in groups):
            return None
        if choice["fingerprint"] != candidate["fingerprint"]:
            continue
        requested = {"version": SHAPE_REVIEW_VERSION,
            "optional_sections": [section["id"] for section in sections],
            "repeatable_groups": [
                {"id": group["id"], "row_ids": [item["id"] for item in group["rows"]]}
                for group in groups
            ]}
        normalized = _normalize_shape_choice(requested, candidate)
        typed = _typed_shape_choice(normalized, candidate) if normalized is not None else None
        if typed == choice:
            return {"version": SHAPE_REVIEW_VERSION, "request_id": payload["request_id"],
                    "fingerprint": payload["shape_fingerprint"], "choice": typed,
                    "acknowledged": True, "reviewed_at": row["timestamp"]}
        return None
    return None


def acknowledge_shape(store, profile_id, application_id, request_id, fingerprint, choice):
    if (not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id)
            or not isinstance(fingerprint, str) or not _FINGERPRINT.fullmatch(fingerprint)):
        raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_INVALID_REQUEST")
    current = preview(store, profile_id, application_id)
    candidate = current.get("shape_choice")
    normalized = _normalize_shape_choice(choice, candidate) if candidate else None
    if (candidate is None or normalized is None or fingerprint != candidate["fingerprint"]
            or current.get("submission_enabled") is not False):
        raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_STALE")
    typed_choice = _typed_shape_choice(normalized, candidate)
    expected = {"version": SHAPE_REVIEW_VERSION, "profile_id": profile_id,
                "application_id": application_id, "request_id": request_id,
                "shape_fingerprint": fingerprint, "choice": typed_choice,
                "acknowledged": True, "submission_enabled": False}
    with store.engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        application = connection.execute(select(
            m.applications.c.id, m.applications.c.route_id,
        ).where(m.applications.c.id == application_id,
                m.applications.c.profile_id == profile_id).with_for_update()).first()
        if application is None:
            raise RehearsalStoreError("APPLICATION_NOT_FOUND")
        locked_profile = connection.execute(select(m.profiles.c.version).where(
            m.profiles.c.id == profile_id).with_for_update()).scalar_one_or_none()
        locked_route = connection.execute(select(m.routes.c.id).where(
            m.routes.c.id == application.route_id).with_for_update()).scalar_one_or_none()
        if locked_profile is None or locked_route is None:
            raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_STALE")
        fresh = preview(store, profile_id, application_id)
        fresh_candidate = fresh.get("shape_choice")
        if (not isinstance(fresh_candidate, dict)
                or fresh_candidate.get("fingerprint") != fingerprint
                or fresh.get("profile_version") != locked_profile
                or fresh.get("route_id") != locked_route):
            raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_STALE")
        prior_rows = list(connection.execute(select(m.audit.c.payload, m.audit.c.timestamp).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == SHAPE_REVIEW_ACTION,
        )).mappings())
        for row in prior_rows:
            payload = row["payload"]
            if isinstance(payload, dict) and payload.get("request_id") == request_id:
                if payload != expected:
                    raise RehearsalStoreError("MOCK_DYNAMIC_SHAPE_REQUEST_ID_REUSED")
                return {"version": SHAPE_REVIEW_VERSION, "request_id": request_id,
                        "fingerprint": fingerprint, "choice": typed_choice,
                        "acknowledged": True, "replayed": True,
                        "reviewed_at": row["timestamp"]}
        store._audit(connection, application_id, SHAPE_REVIEW_ACTION, expected)
    return {"version": SHAPE_REVIEW_VERSION, "request_id": request_id,
            "fingerprint": fingerprint, "choice": typed_choice,
            "acknowledged": True, "replayed": False}


def read(store, profile_id, application_id):
    result = get_application_rehearsal(store, profile_id, application_id, preview_builder=preview)
    if not result["ready"]:
        result["latest_review"] = None
    return result


def has_shape_observation(store, application_id):
    # Durable historical requirement: once any observation for this application recorded a shape,
    # a later empty or fields-only observation must not clear it. A fresh exact shape choice
    # satisfies a run through shape_choice_matches_current; it does not erase this requirement.
    # Payloads are streamed inside the open connection and iteration stops at the first positive,
    # so no full result list is materialised. A SQL JSON-length predicate is not used because
    # the audit payload is a generic JSON column and array-length functions differ by dialect.
    with store.engine.connect() as connection:
        payloads = connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id, m.audit.c.action == ACTION
        ).execution_options(yield_per=64)).scalars()
        for payload in payloads:
            if isinstance(payload, dict) and bool(payload.get("shapes")):
                return True
    return False


def shape_choice_matches_current(store, application_id, preflight, controls):
    application = store.application(application_id)
    profile_id = application["profile_id"]
    application, context, profile = _context(store, profile_id, application_id)
    current_preflight = latest_preflight(store, application_id)
    metadata_fingerprint = (current_preflight.get("metadata_fingerprint")
                            if isinstance(current_preflight, dict) else None)
    if (not isinstance(preflight, dict) or not isinstance(current_preflight, dict)
            or current_preflight.get("is_current") is not True
            or not isinstance(metadata_fingerprint, str)
            or not _FINGERPRINT.fullmatch(metadata_fingerprint)
            or metadata_fingerprint != preflight.get("metadata_fingerprint")):
        return False
    approvals = active_application_answer_reviews(
        store, profile_id, application_id, profile=profile,
        application=application, form_fingerprint=metadata_fingerprint,
    )
    details = _shape_choice_details(profile, _shape_authority(current_preflight), controls,
                                    approvals)
    if details is None:
        return False
    candidate = _shape_candidate(profile_id, application_id, profile["version"],
                                 context, metadata_fingerprint, details)
    if candidate is None:
        return False
    return _latest_shape_review(store, profile_id, application_id, candidate) is not None


def _ready_preview(store, profile_id, application_id):
    result = preview(store, profile_id, application_id)
    if not result["ready"]:
        raise RehearsalStoreError("MOCK_DYNAMIC_REVIEW_UNAVAILABLE")
    return result


def acknowledge(store, profile_id, application_id, request_id, fingerprint):
    return acknowledge_application_rehearsal(store, profile_id, application_id,
        request_id, fingerprint, True, preview_builder=_ready_preview)


def observed_controls(page, controls):
    """Read bounded descriptors only, never values. Unknown identifiers fail closed."""
    result = []
    for control in controls:
        key = control.get("question_id")
        if not isinstance(key, str) or not _ID.fullmatch(key):
            return []
        locator = page.locator('[data-mjobs-question-id="'+key+'"]')
        if locator.count() != 1:
            return []
        descriptor = locator.evaluate("""node => {
          const repeatable = node.closest('[data-mjobs-repeatable]');
          const row = node.closest('[data-mjobs-repeatable-row]');
          const rows = repeatable ? Array.from(repeatable.querySelectorAll('[data-mjobs-repeatable-row]')) : [];
          const rowOrder = row ? rows.indexOf(row) : -1;
          return {
            live: {question_id: node.getAttribute('data-mjobs-question-id'),
              id: node.id || null, name: node.name || null, tag: node.tagName.toLowerCase(),
              input_type: node.type || null,
              required: node.required === true || node.getAttribute('aria-required') === 'true',
              repeatable: Boolean(repeatable),
              repeatable_group: repeatable ? (repeatable.getAttribute('data-mjobs-repeatable') || 'group') : null,
              repeatable_row_id: row ? row.getAttribute('data-mjobs-repeatable-row') : null,
              repeatable_row_order: row && rowOrder >= 0 && rowOrder <= 1 ? rowOrder : null,
              optional: Boolean(node.closest('[data-mjobs-optional-section]')),
              optional_section_id: node.closest('[data-mjobs-optional-section]') ?
                node.closest('[data-mjobs-optional-section]').getAttribute('data-mjobs-optional-section') : null,
              visible: node.getClientRects().length > 0 && getComputedStyle(node).visibility !== 'hidden' &&
              getComputedStyle(node).display !== 'none' && !node.disabled,
              conditional: Boolean(node.closest('[data-mjobs-conditional]') || node.hasAttribute('data-mjobs-dynamic-field'))},
            visible: node.getClientRects().length > 0 && getComputedStyle(node).visibility !== 'hidden' &&
              getComputedStyle(node).display !== 'none' && !node.disabled,
            label: Array.from(node.labels || []).map(label => label.textContent.trim()).join(' '),
            options: Array.from(node.options || []).filter(option => option.value !== '')
              .slice(0, 101).map(option => ({label: option.disabled ? '' : option.label,
                                           value: option.value}))
          };
        }""")
        live = descriptor.pop("live")
        if not descriptor.pop("visible") or any(
                control.get(key, False if key == "optional" else None) != value
                for key, value in live.items()):
            return []
        result.append({**control, **descriptor})
    return result


def fill_reviewed(store, application_id, preflight, controls, page, check, *, timeout_ms):
    descriptors = observed_controls(page, controls)
    reviewed = observe(store, application_id, preflight, descriptors)
    if not reviewed["ready"] or reviewed["latest_review"] is None:
        return False
    for field in reviewed["fields"]:
        check()
        page.set_default_timeout(timeout_ms())
        locator = page.locator('select[id="'+field["control_id"]+'"][name="'+field["control_name"]+
                               '"][data-mjobs-question-id="'+field["question_id"]+'"]')
        locator.select_option(label=field["value"])
        expected = next(item["value"] for item in field["options"] if item["label"] == field["value"])
        if locator.input_value() != expected:
            return False
    # A selection can mutate another control. Neither that mutation nor a
    # concurrent input edit may inherit the earlier acknowledgement.
    if observed_controls(page, controls) != descriptors:
        return False
    current = read(store, reviewed["profile_id"], application_id)
    return current["ready"] and current["fingerprint"] == reviewed["fingerprint"]
