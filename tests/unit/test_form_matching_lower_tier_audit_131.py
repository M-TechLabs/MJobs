"""Offline #131 persisted lower-tier form-matching audit witnesses.

Exercises the existing mock-adapter form-matching entry with synthetic control
metadata and a synthetic page so the real matcher and durable
``APPLICATION_FORM_MATCHING`` audit payload are used without launching a browser.
Only fixed value-free field/tier/control/reason projections are persisted.
"""
import json

import pytest
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.mock_adapter import _match_form_page


_PREFLIGHT = {
    "mappings": [
        {"question_id": "application-id", "question": "Application ID"},
        {"question_id": "fixture_question",
         "question": "Approved fixture answer"},
    ],
}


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


class _FakeFormLocator:
    def __init__(self, controls):
        self._controls = controls

    @property
    def first(self):
        return self

    def count(self):
        return 1

    def evaluate(self, script, argument=None):
        return self._controls


class _FakePage:
    def __init__(self, controls):
        self._form = _FakeFormLocator(controls)

    def locator(self, selector):
        assert selector == "form"
        return self._form


def _run_matching_entry(tmp_path, controls):
    store = Store(f"sqlite:///{(tmp_path / 'matching-audit.sqlite').as_posix()}")
    store.migrate()
    application_id = "synthetic-matching-app-131"
    try:
        result = _match_form_page(
            store, application_id, _PREFLIGHT, _FakePage(controls),
            "review", lambda: None,
        )
    finally:
        store.engine.dispose()
    reopened = Store(store.url)
    try:
        with reopened.engine.connect() as connection:
            rows = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "APPLICATION_FORM_MATCHING",
            )).scalars())
    finally:
        reopened.engine.dispose()
    assert len(rows) == 1
    return result, rows[0]


def test_match_form_page_persists_surrounding_and_controlled_fuzzy_tiers(tmp_path):
    controls = [
        _control("control-surrounding", 0, name="custom_app",
                 placeholder="Application ID"),
        _control("control-fuzzy", 1, name="custom_fixture",
                 labels=["Approved fixture answerr"]),
        _control("control-label", 2, name="custom_confirm",
                 labels=["Confirm fictional test submission"]),
    ]

    result, payload = _run_matching_entry(tmp_path, controls)

    assert result["status"] == "PASS"
    assert payload == {
        "page": "review",
        "status": "PASS",
        "reason": None,
        "fields": [
            {
                "field_id": "application-id",
                "status": "MATCHED",
                "tier": "SURROUNDING_TEXT",
                "control_id": "control-surrounding",
                "reason": None,
            },
            {
                "field_id": "fixture_question",
                "status": "MATCHED",
                "tier": "CONTROLLED_FUZZY",
                "control_id": "control-fuzzy",
                "reason": None,
            },
            {
                "field_id": "confirmed",
                "status": "MATCHED",
                "tier": "LABELS",
                "control_id": "control-label",
                "reason": None,
            },
        ],
    }
    serialized = json.dumps(payload, sort_keys=True)
    for private_value in (
            "Application ID", "Approved fixture answer",
            "Confirm fictional test submission", "custom_app"):
        assert private_value not in serialized


@pytest.mark.parametrize(
    ("field_id", "controls", "expected_tier", "expected_reason"),
    [
        (
            "application-id",
            [
                _control("control-a", 0, name="custom_a",
                         placeholder="Application ID"),
                _control("control-b", 1, name="custom_b",
                         placeholder="Application ID"),
                _control("control-fixture", 2, name="custom_fixture",
                         labels=["Approved fixture answer"]),
                _control("control-confirm", 3, name="custom_confirm",
                         labels=["Confirm fictional test submission"]),
            ],
            "SURROUNDING_TEXT",
            "AMBIGUOUS_MATCH",
        ),
        (
            "fixture_question",
            [
                _control("control-app", 0, name="custom_app",
                         placeholder="Application ID"),
                _control("control-fuzzy-a", 1, name="custom_fa",
                         labels=["Approved fixture answerr"]),
                _control("control-fuzzy-b", 2, name="custom_fb",
                         labels=["Approved fixture answerrr"]),
                _control("control-confirm", 3, name="custom_confirm",
                         labels=["Confirm fictional test submission"]),
            ],
            "CONTROLLED_FUZZY",
            "AMBIGUOUS_FUZZY_MATCH",
        ),
    ],
)
def test_match_form_page_persists_lower_tier_fail_closed_readback(
    tmp_path, field_id, controls, expected_tier, expected_reason,
):
    result, payload = _run_matching_entry(tmp_path, controls)

    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == expected_reason
    assert payload["status"] == "REVIEW_REQUIRED"
    assert payload["reason"] == expected_reason
    row = next(item for item in payload["fields"]
               if item["field_id"] == field_id)
    assert row == {
        "field_id": field_id,
        "status": "MANUAL_REVIEW_REQUIRED",
        "tier": expected_tier,
        "control_id": None,
        "reason": expected_reason,
    }
