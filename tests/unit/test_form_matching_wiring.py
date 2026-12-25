"""Contract tests for ordered form-matching wiring (MJ-REQ-130)."""

import pytest

from services.applications.form_matching_order import (
    ARIA_ROLES,
    CONTROLLED_FUZZY,
    LABELS,
    MANUAL_REVIEW_REQUIRED,
    MATCHED,
    REASON_AMBIGUOUS_FUZZY_MATCH,
    REASON_AMBIGUOUS_MATCH,
    REASON_INVALID_MATCH_EVIDENCE,
    REASON_OCR_FALLBACK_UNAVAILABLE,
    SEMANTIC_DOM,
    STABLE_ADAPTER_SELECTORS,
    SURROUNDING_TEXT,
    VISUAL_OCR_FALLBACK,
)
from services.applications.form_matching_wiring import (
    FormMatchEvidenceError,
    form_matching_audit_payload,
    match_form_fields,
    validate_selector_contract,
)


def _control(control_id="control-0", **overrides):
    row = {
        "control_id": control_id,
        "control_index": 0,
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
    row.update(overrides)
    return row


def _match(field_id, label, controls):
    return match_form_fields(
        [{"field_id": field_id, "label": label}], controls,
    )


def test_adapter_selector_tier_resolves_one_control():
    result = _match(
        "email", "Email Address",
        [_control(adapter_fields=["email"], labels=["Different label"])],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0] == {
        "field_id": "email",
        "status": MATCHED,
        "tier": STABLE_ADAPTER_SELECTORS,
        "control_id": "control-0",
        "reason": None,
    }


def test_label_tier_resolves_one_control():
    result = _match(
        "email", "Email Address",
        [_control(labels=["  Email   Address "])],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == LABELS
    assert result["fields"][0]["control_id"] == "control-0"


def test_aria_role_tier_resolves_one_control():
    result = _match(
        "contact", "Contact Email",
        [_control(aria_label="Contact Email", role="textbox", name="other")],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == ARIA_ROLES
    assert result["fields"][0]["control_id"] == "control-0"


@pytest.mark.parametrize("role", [None, "", "presentation", "none", "generic"])
def test_aria_role_tier_requires_a_recognized_extracted_role(role):
    result = _match(
        "contact", "Contact Email",
        [_control(aria_label="Contact Email", role=role, name="contact")],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == SEMANTIC_DOM
    assert result["fields"][0]["control_id"] == "control-0"


def test_aria_role_tier_uses_extracted_role_to_filter_matching_controls():
    result = _match(
        "contact", "Contact Email",
        [
            _control("control-presentation",
                     aria_label="Contact Email", role="presentation"),
            _control("control-combobox",
                     aria_label="Contact Email", role="combobox"),
        ],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == ARIA_ROLES
    assert result["fields"][0]["control_id"] == "control-combobox"


def test_aria_role_tier_still_fails_closed_when_matching_roles_are_ambiguous():
    result = _match(
        "contact", "Contact Email",
        [
            _control("control-a", aria_label="Contact Email", role="textbox"),
            _control("control-b", aria_label="Contact Email", role="searchbox"),
            _control("control-lower", name="contact"),
        ],
    )
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_AMBIGUOUS_MATCH
    assert result["fields"][0]["tier"] == ARIA_ROLES
    assert result["fields"][0]["control_id"] is None


def test_semantic_dom_tier_resolves_one_control():
    result = _match(
        "remote", "Remote role",
        [_control(name="remote", labels=["Other"])],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == SEMANTIC_DOM
    assert result["fields"][0]["control_id"] == "control-0"


def test_surrounding_text_tier_resolves_one_control():
    result = _match(
        "custom_note", "Additional context",
        [_control(placeholder="Additional context", name="custom-field")],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == SURROUNDING_TEXT
    assert result["fields"][0]["control_id"] == "control-0"


def test_explicit_nearby_text_resolves_one_control():
    result = _match(
        "custom_note", "Additional context",
        [_control(nearby_text="Additional context", name="custom-field")],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == SURROUNDING_TEXT
    assert result["fields"][0]["control_id"] == "control-0"


def test_unlinked_absent_nearby_text_leaves_field_for_user():
    result = _match(
        "custom_note", "Additional context",
        [_control(nearby_text=None, name="custom-field")],
    )
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_OCR_FALLBACK_UNAVAILABLE
    assert result["fields"][0]["status"] == MANUAL_REVIEW_REQUIRED
    assert result["fields"][0]["control_id"] is None


def test_shared_explicit_nearby_text_fails_closed_as_ambiguous():
    result = _match(
        "custom_note", "Additional context",
        [
            _control("control-a", nearby_text="Additional context", name="field-a"),
            _control("control-b", nearby_text="Additional context", name="field-b"),
        ],
    )
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_AMBIGUOUS_MATCH
    assert result["fields"][0]["status"] == MANUAL_REVIEW_REQUIRED
    assert result["fields"][0]["tier"] == SURROUNDING_TEXT
    assert result["fields"][0]["control_id"] is None


@pytest.mark.parametrize("context_key", ["section_heading", "fieldset_legend"])
def test_heading_and_legend_do_not_match_surrounding_text_or_fuzzy(context_key):
    result = _match(
        "custom_note", "Additional context",
        [_control(name="wrong_box", nearby_text=None, **{context_key: "Additional context"})],
    )
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_OCR_FALLBACK_UNAVAILABLE
    assert result["fields"][0]["status"] == MANUAL_REVIEW_REQUIRED
    assert result["fields"][0]["tier"] == VISUAL_OCR_FALLBACK
    assert result["fields"][0]["control_id"] is None


def test_controlled_fuzzy_tier_resolves_one_qualified_control():
    result = _match(
        "custom_note", "Phone Number",
        [_control(labels=["Phone Numbers"])],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == CONTROLLED_FUZZY
    assert result["fields"][0]["control_id"] == "control-0"


def test_earlier_usable_tier_wins_over_lower_tiers():
    controls = [
        _control("control-selector", adapter_fields=["email"], labels=["Other"]),
        _control("control-label", labels=["Email Address"], name="email"),
    ]
    result = _match("email", "Email Address", controls)

    assert result["fields"][0]["tier"] == STABLE_ADAPTER_SELECTORS
    assert result["fields"][0]["control_id"] == "control-selector"


def test_labels_precede_semantic_dom():
    controls = [
        _control("control-label", labels=["Remote role"]),
        _control("control-name", name="remote"),
    ]
    result = _match("remote", "Remote role", controls)

    assert result["fields"][0]["tier"] == LABELS
    assert result["fields"][0]["control_id"] == "control-label"


@pytest.mark.parametrize(("tier_kwargs", "expected_tier", "lower_kwargs"), [
    ({"adapter_fields": ["email"]}, STABLE_ADAPTER_SELECTORS,
     {"labels": ["Email Address"]}),
    ({"labels": ["Email Address"]}, LABELS, {"name": "email"}),
    ({"aria_label": "Email Address"}, ARIA_ROLES, {"name": "email"}),
    ({"name": "email"}, SEMANTIC_DOM, {"placeholder": "Email Address"}),
])
def test_ambiguous_tier_fails_closed_without_falling_through(
    tier_kwargs, expected_tier, lower_kwargs,
):
    controls = [
        _control("control-a", **tier_kwargs),
        _control("control-b", **tier_kwargs),
        _control("control-lower", **lower_kwargs),
    ]
    result = _match("email", "Email Address", controls)

    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_AMBIGUOUS_MATCH
    assert result["fields"][0]["status"] == MANUAL_REVIEW_REQUIRED
    assert result["fields"][0]["control_id"] is None
    assert result["fields"][0]["tier"] == expected_tier


def test_ambiguous_fuzzy_tier_fails_closed():
    result = _match(
        "custom_note", "Phone Number",
        [
            _control("control-a", labels=["Phone Numbers"]),
            _control("control-b", labels=["Phone Numberr"]),
        ],
    )

    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_AMBIGUOUS_FUZZY_MATCH
    assert result["fields"][0]["tier"] == CONTROLLED_FUZZY
    assert result["fields"][0]["control_id"] is None


def test_absent_non_visual_evidence_fails_closed_without_ocr():
    result = _match(
        "custom_note", "Unmatched logical field",
        [_control(labels=["Different"], name="different", id="different")],
    )

    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_OCR_FALLBACK_UNAVAILABLE
    assert result["fields"][0]["status"] == MANUAL_REVIEW_REQUIRED
    assert result["fields"][0]["tier"] == VISUAL_OCR_FALLBACK
    assert result["fields"][0]["control_id"] is None
    assert result["fields"][0]["status"] != "OCR_FALLBACK_ELIGIBLE"


def test_duplicate_control_assignment_fails_closed():
    result = match_form_fields(
        [
            {"field_id": "country_a", "label": "Country"},
            {"field_id": "country_b", "label": "Country"},
        ],
        [_control(labels=["Country"])],
    )

    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == "DUPLICATE_CONTROL_MATCH"
    for row in result["fields"]:
        assert row["status"] == MANUAL_REVIEW_REQUIRED
        assert row["reason"] == "DUPLICATE_CONTROL_MATCH"
        assert row["control_id"] is None


@pytest.mark.parametrize("controls", [
    [],
    [_control(control_id=" bad")],
    [_control(control_id="c1"), _control(control_id="c1")],
    [_control(labels=["x" * 201])],
    [_control(adapter_fields=["email"], name="x"), _control(control_id="control-1", value="secret")],
])
def test_malformed_controls_fail_closed(controls):
    result = _match("email", "Email Address", controls)

    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == REASON_INVALID_MATCH_EVIDENCE
    assert result["fields"] == []


def test_audit_payload_is_value_free_and_strips_control_descriptors():
    result = _match(
        "email", "Email Address",
        [_control(labels=["Email Address"], name="email")],
    )
    payload = form_matching_audit_payload("main", result)

    assert payload == {
        "page": "main",
        "status": "PASS",
        "reason": None,
        "fields": [{
            "field_id": "email",
            "status": MATCHED,
            "tier": LABELS,
            "control_id": "control-0",
            "reason": None,
        }],
    }
    assert "Email Address" not in str(payload)
    assert "labels" not in payload
    assert "controls" not in payload


def test_selector_contract_validation_is_bounded():
    assert validate_selector_contract(None) == {}
    assert validate_selector_contract({"email": 'input[name="email"]'}) == {
        "email": 'input[name="email"]',
    }
    for invalid in (
        [],
        {"": "input"},
        {"email": ""},
        {"email": " input"},
        {"email": "x" * 201},
        {"bad field": "input"},
    ):
        with pytest.raises(FormMatchEvidenceError):
            validate_selector_contract(invalid)
