"""Durable value-free fallback-order selection provenance for native observations.

The public observation receipt intentionally keeps its original compact schema.
This separate #131 receipt records which ordered-matching tier selected each
reviewed native field for the exact observation receipt, and revalidates that
binding after reload. It retains only fixed field keys, generated control IDs,
tier/status/reason codes and digests; no page text, labels, answers or values.
"""
from __future__ import annotations

import hashlib
import json
import re

from sqlalchemy import select

from packages.persistence import models as m

ACTION = "APPLICATION_FORM_MATCH_PROVENANCE_V1"
SCHEMA_VERSION = 1
PROVIDERS = frozenset({"greenhouse", "lever", "ashby"})
FIELD_KEYS = frozenset({
    "name", "email", "resume", "cover_letter",
    "country", "remote", "fixture_question",
})
MATCHED_TIERS = frozenset({
    "STABLE_ADAPTER_SELECTORS",
    "LABELS",
    "ARIA_ROLES",
    "SEMANTIC_DOM",
    "SURROUNDING_TEXT",
    "CONTROLLED_FUZZY",
})
_PAYLOAD_KEYS = frozenset({
    "schema_version", "provider", "application_id", "attempt_id",
    "observation_sha256", "analysis_sha256", "template_sha256",
    "fields", "receipt_sha256",
})
_FIELD_ROW_KEYS = frozenset({
    "field_key", "status", "tier", "control_id", "reason",
})
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_CONTROL_ID = re.compile(r"control-[0-9]{1,3}\Z")


def _digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=True, allow_nan=False,
    ).encode("ascii")).hexdigest()


def _implicit_role(tag, input_type):
    if tag == "select":
        return "combobox"
    if tag == "textarea":
        return "textbox"
    if tag == "input":
        kind = input_type.casefold() if isinstance(input_type, str) else "text"
        if kind in {"checkbox", "radio"}:
            return kind
        if kind == "file":
            return "button"
        return "textbox"
    return None


def _selector_matches(provider, field_key, control):
    if provider == "ashby":
        expected_id = "ashby-" + field_key.replace("_", "-")
        return control.get("id") == expected_id
    return control.get("name") == field_key


def _controls_from_analysis(provider, analysis, control_required):
    from services.applications.owned_ats_execution import _LABELS

    if (not isinstance(provider, str) or provider not in PROVIDERS
            or not isinstance(analysis, dict)
            or analysis.get("status") != "PASS"
            or not isinstance(analysis.get("fields"), list)
            or set(_LABELS) != FIELD_KEYS
            or not isinstance(control_required, dict)
            or set(control_required) != FIELD_KEYS
            or any(control_required[key] is not True for key in control_required)):
        return None, None
    fields = analysis["fields"]
    if len(fields) != len(FIELD_KEYS):
        return None, None
    fields_by_name = {}
    for field in fields:
        name = field.get("name") if isinstance(field, dict) else None
        if (not isinstance(name, str) or name not in FIELD_KEYS
                or name in fields_by_name):
            return None, None
        tag = field.get("tag")
        if not isinstance(tag, str) or tag.casefold() not in {
                "input", "select", "textarea"}:
            return None, None
        fields_by_name[name] = field
    if set(fields_by_name) != FIELD_KEYS:
        return None, None

    controls = []
    for index, field in enumerate(fields):
        tag = field["tag"].casefold()
        input_type = field.get("input_type")
        role = field.get("role")
        if not isinstance(role, str):
            role = _implicit_role(tag, input_type)
        labels = field.get("labels")
        labels = list(labels) if isinstance(labels, list) else []
        adapter_fields = [
            key for key in _LABELS
            if _selector_matches(provider, key, field)
        ]
        controls.append({
            "control_id": f"control-{index}",
            "control_index": index,
            "tag": tag,
            "input_type": input_type,
            "name": field.get("name"),
            "id": field.get("id"),
            "placeholder": field.get("placeholder"),
            "aria_label": field.get("aria_label"),
            "role": role,
            "labels": labels,
            "nearby_text": field.get("nearby_text"),
            "section_heading": field.get("section_heading"),
            "fieldset_legend": field.get("fieldset_legend"),
            "adapter_fields": adapter_fields,
        })
    specs = [
        {"field_id": key, "label": _LABELS[key]}
        for key in _LABELS
    ]
    return specs, controls


def build_selection_provenance(
    *, provider, analysis, control_required, application_id, attempt_id,
    observation_sha256, analysis_sha256, template_sha256, decisions=None,
):
    """Build one value-free, digests-bound selection receipt or fail closed."""
    if (not isinstance(provider, str) or provider not in PROVIDERS
            or not isinstance(application_id, str) or not application_id
            or not isinstance(attempt_id, str) or not attempt_id
            or any(not isinstance(value, str) or not _SHA256.fullmatch(value)
                   for value in (observation_sha256, analysis_sha256,
                                 template_sha256))):
        return None
    specs, controls = _controls_from_analysis(
        provider, analysis, control_required)
    if specs is None:
        return None
    expected = {field["name"]: f"control-{index}"
                for index, field in enumerate(analysis["fields"])}
    if decisions is not None:
        if (type(decisions) is not tuple or len(decisions) != len(FIELD_KEYS)
                or any(type(row) is not tuple or len(row) != 5 for row in decisions)):
            return None
        rows = [dict(zip(("field_id", "status", "tier", "control_id", "reason"), row))
                for row in decisions]
        if any(any(type(row[key]) is not str for key in
                   ("field_id", "status", "tier", "control_id"))
               or row["reason"] is not None for row in rows):
            return None
        if any(not isinstance(row["field_id"], str)
               or row["control_id"] != expected.get(row["field_id"]) for row in rows):
            return None
    else:
        from services.applications.form_matching_wiring import (
            FormMatchEvidenceError, match_form_fields, validate_controls,
        )
        try:
            validated = validate_controls(
                controls, allowed_adapter_fields={spec["field_id"] for spec in specs},
            )
            result = match_form_fields(specs, validated)
        except (FormMatchEvidenceError, TypeError, ValueError):
            return None
        rows = result.get("fields") if isinstance(result, dict) else None
        if (not isinstance(result, dict) or result.get("status") != "PASS"
                or not isinstance(rows, list) or len(rows) != len(FIELD_KEYS)):
            return None
        if any(not isinstance(row, dict)
               or row.get("control_id") != expected.get(row.get("field_id"))
               for row in rows):
            return None
    projected = []
    for row in rows:
        tier = row.get("tier") if isinstance(row, dict) else None
        if (not isinstance(row, dict) or row.get("status") != "MATCHED"
                or not isinstance(tier, str) or tier not in MATCHED_TIERS
                or row.get("reason") is not None
                or not isinstance(row.get("field_id"), str)
                or row.get("field_id") not in FIELD_KEYS):
            return None
        control_id = row.get("control_id")
        if not isinstance(control_id, str) or not _CONTROL_ID.fullmatch(control_id):
            return None
        projected.append({
            "field_key": row["field_id"],
            "status": "MATCHED",
            "tier": tier,
            "control_id": control_id,
            "reason": None,
        })
    if ({row["field_key"] for row in projected} != FIELD_KEYS
            or len({row["control_id"] for row in projected}) != len(FIELD_KEYS)):
        return None
    projected.sort(key=lambda row: row["field_key"])
    payload = {
        "schema_version": SCHEMA_VERSION,
        "provider": provider,
        "application_id": application_id,
        "attempt_id": attempt_id,
        "observation_sha256": observation_sha256,
        "analysis_sha256": analysis_sha256,
        "template_sha256": template_sha256,
        "fields": projected,
    }
    payload["receipt_sha256"] = _digest(payload)
    return payload


def record_selection_provenance(
    store, connection, *, application_id, attempt_id, provider, analysis,
    control_required, observation_sha256, analysis_sha256, template_sha256, decisions=None,
):
    """Append the separate selection receipt in the caller's transaction."""
    payload = build_selection_provenance(
        provider=provider, analysis=analysis, control_required=control_required,
        application_id=application_id, attempt_id=attempt_id,
        observation_sha256=observation_sha256,
        analysis_sha256=analysis_sha256,
        template_sha256=template_sha256,
        decisions=decisions,
    )
    if payload is None:
        return None
    existing = list(connection.execute(select(m.audit.c.payload).where(
        m.audit.c.entity_id == application_id,
        m.audit.c.action == ACTION,
    ).limit(101)).scalars())
    if (len(existing) >= 100
            or any(isinstance(row, dict) and row.get("attempt_id") == attempt_id
                   for row in existing)):
        return None
    store._audit(connection, application_id, ACTION, payload)
    return payload


def _valid_field_rows(fields):
    if not isinstance(fields, list) or len(fields) != len(FIELD_KEYS):
        return None
    seen_fields = set()
    seen_controls = set()
    for row in fields:
        if not isinstance(row, dict) or set(row) != _FIELD_ROW_KEYS:
            return None
        field_key = row.get("field_key")
        if (not isinstance(field_key, str) or field_key not in FIELD_KEYS
                or field_key in seen_fields):
            return None
        tier = row.get("tier")
        if (row.get("status") != "MATCHED"
                or not isinstance(tier, str) or tier not in MATCHED_TIERS
                or row.get("reason") is not None):
            return None
        control_id = row.get("control_id")
        if (not isinstance(control_id, str)
                or not _CONTROL_ID.fullmatch(control_id)
                or control_id in seen_controls):
            return None
        seen_fields.add(field_key)
        seen_controls.add(control_id)
    if seen_fields != FIELD_KEYS:
        return None
    return seen_fields


def validate_selection_provenance(
    payload, *, application_id, attempt_id, observation_receipt,
):
    """Return a bounded copy only when provenance and observation agree."""
    if not isinstance(payload, dict):
        return None
    schema_version = payload.get("schema_version")
    provider = payload.get("provider")
    payload_application_id = payload.get("application_id")
    payload_attempt_id = payload.get("attempt_id")
    if (set(payload) != _PAYLOAD_KEYS
            or type(schema_version) is not int
            or schema_version != SCHEMA_VERSION
            or not isinstance(provider, str)
            or provider not in PROVIDERS
            or not isinstance(payload_application_id, str)
            or not payload_application_id
            or not isinstance(payload_attempt_id, str)
            or not payload_attempt_id
            or payload_application_id != application_id
            or payload_attempt_id != attempt_id
            or any(not isinstance(payload.get(key), str)
                   or not _SHA256.fullmatch(payload[key])
                   for key in ("observation_sha256", "analysis_sha256",
                               "template_sha256"))):
        return None
    try:
        expected_digest = _digest({
                key: value for key, value in payload.items()
                if key != "receipt_sha256"
        })
    except (TypeError, ValueError):
        return None
    if payload.get("receipt_sha256") != expected_digest:
        return None
    field_keys = _valid_field_rows(payload.get("fields"))
    if field_keys is None or not isinstance(observation_receipt, dict):
        return None
    if (observation_receipt.get("application_id") != application_id
            or observation_receipt.get("attempt_id") != attempt_id
            or observation_receipt.get("provider") != payload["provider"]
            or observation_receipt.get("observation_sha256")
            != payload["observation_sha256"]
            or observation_receipt.get("analysis_sha256")
            != payload["analysis_sha256"]
            or observation_receipt.get("template_sha256")
            != payload["template_sha256"]):
        return None
    observation = observation_receipt.get("observation")
    observed_fields = observation.get("fields") if isinstance(observation, dict) else None
    if not isinstance(observed_fields, list):
        return None
    observed_keys = [
        field.get("field_key") for field in observed_fields
        if isinstance(field, dict)
    ]
    if (len(observed_keys) != len(observed_fields)
            or any(not isinstance(key, str) for key in observed_keys)
            or set(observed_keys) != field_keys):
        return None
    return {
        **payload,
        "fields": [dict(row) for row in payload["fields"]],
    }


def _read_selection_provenance(store, application_id, attempt_id):
    if (not isinstance(application_id, str) or not application_id
            or not isinstance(attempt_id, str) or not attempt_id):
        return None
    from services.applications.adapter_evidence_receipts import (
        read_current_adapter_evidence,
    )
    observation_receipt = read_current_adapter_evidence(
        store, application_id, attempt_id)
    if observation_receipt is None:
        return None
    with store.engine.connect() as connection:
        rows = list(connection.execute(select(m.audit.c.payload).where(
            m.audit.c.entity_id == application_id,
            m.audit.c.action == ACTION,
        ).limit(101)).scalars())
    if len(rows) > 100:
        return None
    matching = [
        payload for payload in rows
        if isinstance(payload, dict) and payload.get("attempt_id") == attempt_id
    ]
    if len(matching) != 1:
        return None
    return validate_selection_provenance(
        matching[0], application_id=application_id, attempt_id=attempt_id,
        observation_receipt=observation_receipt,
    )


def read_selection_provenance(store, application_id, attempt_id):
    """Return validated durable selection provenance after reload, or None."""
    try:
        return _read_selection_provenance(store, application_id, attempt_id)
    except Exception:
        return None
