"""Ordered fallback and stale reviewed-mapping controls for #131.

These tests exercise the ordinary mock-adapter review caller and its durable
value-free audit readback, plus the owned fixture review binding contract.
Only synthetic metadata and temporary SQLite storage are used.
"""

import pytest
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.form_matching_order import (
    LABELS,
    MATCHED,
    SEMANTIC_DOM,
    SURROUNDING_TEXT,
)
from services.applications.form_matching_wiring import match_form_fields
from services.applications.form_match_provenance_receipt import (
    build_selection_provenance,
    read_selection_provenance,
)
from services.applications.adapter_evidence_receipts import (
    _implementation_revision,
    read_current_adapter_evidence,
    record_adapter_evidence,
)
from services.applications.mock_adapter import _match_form_page
from services.applications.owned_ats_fixture import OwnedATSFixtureError, freeze_fixture
from tests.unit.test_form_match_provenance_receipt_131 import (
    _analysis_for,
    _CONTROL_REQUIRED,
    _HASHES,
    _synthetic_witness,
)
from tests.unit.test_owned_ats_fixture import fixture_inputs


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


def _match(field_id, label, controls):
    return match_form_fields(
        [{"field_id": field_id, "label": label}], controls,
    )


def test_semantic_dom_ignores_placeholder_and_unrecognized_role_aria_evidence():
    placeholder_only = _match(
        "email", "Email",
        [_control("control-placeholder", 0, name="custom", placeholder="Email")],
    )
    assert placeholder_only["status"] == "PASS"
    assert placeholder_only["fields"][0]["tier"] == SURROUNDING_TEXT
    assert placeholder_only["fields"][0]["control_id"] == "control-placeholder"

    name_wins = _match(
        "email", "Email",
        [
            _control("control-name", 0, name="email"),
            _control("control-placeholder", 1, name="custom", placeholder="Email"),
        ],
    )
    assert name_wins["status"] == "PASS"
    assert name_wins["fields"][0]["tier"] == SEMANTIC_DOM
    assert name_wins["fields"][0]["control_id"] == "control-name"

    invalid_role = _match(
        "email", "Email",
        [
            _control("control-name", 0, name="email"),
            _control(
                "control-presentation", 1, name="other",
                aria_label="Email", role="presentation",
            ),
        ],
    )
    assert invalid_role["status"] == "PASS"
    assert invalid_role["fields"][0]["tier"] == SEMANTIC_DOM
    assert invalid_role["fields"][0]["control_id"] == "control-name"


def test_label_tier_uses_both_logical_label_and_field_id():
    result = _match(
        "email", "Email Address",
        [_control("control-label", 0, labels=["Email"], name="custom")],
    )
    assert result["status"] == "PASS"
    assert result["fields"][0]["tier"] == LABELS
    assert result["fields"][0]["control_id"] == "control-label"


def test_conflicting_field_id_and_label_semantics_fail_closed():
    result = _match(
        "email", "Country",
        [_control("control-country", 0, name="country")],
    )
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == "INVALID_MATCH_EVIDENCE"
    assert result["fields"] == []


def _review_preflight(**labels):
    questions = {
        "name": "Name",
        "email": "Email",
        "resume": "Resume",
        "cover-letter": "Cover letter",
        "country": "Country",
        "remote": "Remote role",
        "application-id": "Application ID",
        "fixture_question": "Approved fixture answer",
    }
    questions.update(labels)
    return {
        "mappings": [
            {"question_id": key, "question": value}
            for key, value in questions.items()
        ],
    }


def _main_controls(target_controls):
    matched = [
        _control(f"control-other-{field_id}", index, adapter_fields=[field_id])
        for index, field_id in enumerate((
            "name", "resume", "cover-letter", "supporting_documents",
            "country", "remote", "reviewed",
        ), start=2)
    ]
    return target_controls + matched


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


def _run_review(tmp_path, controls, preflight):
    store = Store(f"sqlite:///{(tmp_path / 'reviewed-mapping-131.sqlite').as_posix()}")
    store.migrate()
    application_id = "synthetic-reviewed-mapping-131"
    try:
        result = _match_form_page(
            store, application_id, preflight, _FakePage(controls),
            "main", lambda: None,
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


def test_ordinary_review_placeholder_does_not_beat_semantic_dom(tmp_path):
    controls = _main_controls([
        _control("control-email", 0, name="email"),
        _control("control-placeholder", 1, name="custom", placeholder="Email"),
    ])
    result, payload = _run_review(tmp_path, controls, _review_preflight())
    assert result["status"] == "PASS"
    email = next(row for row in result["fields"] if row["field_id"] == "email")
    assert email == {
        "field_id": "email",
        "status": MATCHED,
        "tier": SEMANTIC_DOM,
        "control_id": "control-email",
        "reason": None,
    }
    assert payload["status"] == "PASS"
    assert next(row for row in payload["fields"]
                if row["field_id"] == "email") == email


def test_ordinary_review_refuses_stale_mapping_conflicting_field_signals(tmp_path):
    controls = _main_controls([
        _control("control-email", 0, name="email"),
        _control("control-phone", 1, name="phone", aria_label="Country"),
    ])
    preflight = _review_preflight(email="Country")
    result, payload = _run_review(tmp_path, controls, preflight)
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["reason"] == "INVALID_MATCH_EVIDENCE"
    assert result["fields"] == []
    assert payload == {
        "page": "main",
        "status": "REVIEW_REQUIRED",
        "reason": "INVALID_MATCH_EVIDENCE",
        "fields": [],
    }


def _reviewed_custom_inputs(field, question):
    inputs = fixture_inputs("greenhouse", custom=True)
    inputs["analysis"]["fields"] = [
        field for field in inputs["analysis"]["fields"]
        if field["name"] != "availability"
    ]
    # Recompute the exact analyzer projection for the synthetic controls.
    from services.applications.form_analysis import analyze_controls
    raw = [
        {"tag": "input", "name": "email", "input_type": "email"},
        {"tag": "input", "name": "resume", "input_type": "file"},
        {"tag": "input", "name": "cover_letter", "input_type": "file"},
        field,
    ]
    analysis = analyze_controls(raw)
    assert analysis["status"] == "PASS", analysis
    inputs["analysis"] = analysis
    inputs["profile"]["answers"][0]["question"] = question
    inputs["reviewed_fields"] = ({
        "field_key": field["name"], "answer_id": "availability-1",
    },)
    return inputs


def test_fixture_review_rejects_conflicting_placeholder_binding():
    inputs = _reviewed_custom_inputs(
        {"tag": "textarea", "name": "availability", "placeholder": "Email"},
        "Email",
    )
    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_FIELD_REVIEW_REQUIRED"):
        freeze_fixture(**inputs)


def test_fixture_review_uses_semantic_dom_before_placeholder_when_signals_differ():
    inputs = _reviewed_custom_inputs(
        {"tag": "textarea", "name": "availability", "placeholder": "Email"},
        "Availability",
    )
    contract = freeze_fixture(**inputs)
    assert contract.reviewed_fields[0].field_key == "availability"


def test_reconstructed_provenance_refuses_crossed_name_and_selector_signals():
    analysis = _analysis_for(
        "ashby", id_overrides={"name": "ashby-email", "email": "ashby-name"},
    )
    assert build_selection_provenance(
        provider="ashby", analysis=analysis, control_required=_CONTROL_REQUIRED,
        application_id="synthetic-app-131", attempt_id="synthetic-attempt-131",
        **_HASHES,
    ) is None


def test_independent_receipt_entry_omits_selection_for_crossed_mapping(tmp_path):
    witness = _synthetic_witness(
        tmp_path,
        analysis=_analysis_for(
            "ashby", id_overrides={"name": "ashby-email", "email": "ashby-name"},
        ),
    )
    store = witness["store"]
    try:
        revision = _implementation_revision("ashby", witness["adapter"])
        record_adapter_evidence(
            store,
            application=witness["application"],
            route=witness["route"],
            profile=witness["profile"],
            documents=witness["documents"],
            adapter=witness["adapter"],
            native=witness["native"],
            questionnaire=witness["questionnaire"],
            observed=witness["observed"],
            template=witness["template"],
            analysis=witness["analysis"],
            implementation_revision_before=revision,
            implementation_revision_after=revision,
            observed_at_utc=witness["observed_at"],
            attempt_id=witness["attempt_id"],
            request_id=witness["request_id"],
            control_required=_CONTROL_REQUIRED,
        )
        with store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == witness["request_id"],
            ).values(state="COMPLETED"))
            connection.execute(update(m.attempts).where(
                m.attempts.c.id == witness["attempt_id"],
            ).values(state="DRY_RUN_COMPLETE"))
        assert read_current_adapter_evidence(
            store, witness["application_id"], witness["attempt_id"],
        ) is not None
        assert read_selection_provenance(
            store, witness["application_id"], witness["attempt_id"],
        ) is None
    finally:
        store.engine.dispose()
