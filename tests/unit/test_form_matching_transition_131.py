"""Synthetic offline regression for ordered form-matching evidence (MJ-REQ-130 / #131).

Covers the ARIA_ROLES -> SEMANTIC_DOM ordering transition with one distinct
eligible control per tier. The evidence premise is asserted directly so a
fixture drift that makes either control eligible for both tiers is detected.
"""

from services.applications.form_matching_order import ARIA_ROLES, MATCHED
from services.applications.form_matching_wiring import (
    _field_evidence,
    _validate_field_specs,
    match_form_fields,
    validate_controls,
)


def _control(control_id, control_index, **overrides):
    control = {
        "control_id": control_id,
        "control_index": control_index,
        "tag": "input",
        "input_type": "text",
        "name": None,
        "id": None,
        "placeholder": None,
        "aria_label": None,
        "role": "textbox",
        "labels": [],
        "nearby_text": None,
        "section_heading": None,
        "fieldset_legend": None,
        "adapter_fields": [],
    }
    control.update(overrides)
    return control


def test_aria_roles_unique_evidence_precedes_semantic_dom_unique_evidence():
    field_specs = [{"field_id": "custom_note", "label": "Additional context"}]
    controls = [
        _control("control-aria", 0, aria_label="custom_note"),
        _control("control-semantic", 1, name="custom_note"),
    ]

    # Premise: ARIA_ROLES has exactly control-aria and SEMANTIC_DOM has
    # exactly control-semantic; no other non-OCR tier has any candidate.
    specs = _validate_field_specs(field_specs)
    validated = validate_controls(
        controls, allowed_adapter_fields={spec["field_id"] for spec in specs},
    )
    evidence = _field_evidence(specs[0], validated)
    assert evidence["adapter_selectors"] == []
    assert evidence["labels"] == []
    assert evidence["aria_roles"] == ["control-aria"]
    assert evidence["semantic_dom"] == ["control-semantic"]
    assert evidence["surrounding_text"] == []
    assert evidence["fuzzy_candidates"] == []
    assert evidence["trusted_visual_ocr_capability"] is False

    result = match_form_fields(field_specs, controls)

    assert result["status"] == "PASS"
    assert result["fields"] == [{
        "field_id": "custom_note",
        "status": MATCHED,
        "tier": ARIA_ROLES,
        "control_id": "control-aria",
        "reason": None,
    }]
