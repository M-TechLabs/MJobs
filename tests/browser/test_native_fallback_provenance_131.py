"""Mounted headless Chromium fallback-transition provenance for MJ-REQ-130 / #131.

Uses real headless Chromium DOM extraction through the shared ordered matching
wiring, the real Ashby ordered matcher, and the adapter evidence receipt entry
with the observed decisions on a synthetic SQLite witness on ephemeral loopback
only; no network, submission or applicant data is used.
"""
import json

import pytest
from playwright.sync_api import sync_playwright
from sqlalchemy import update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.adapter_evidence_receipts import (
    _implementation_revision,
    read_current_adapter_evidence,
    record_adapter_evidence,
)
from services.applications.form_match_provenance_receipt import (
    FIELD_KEYS,
    read_selection_provenance,
)
from services.applications.form_matching_wiring import (
    extract_form_match_controls,
    match_form_fields,
)
from services.applications.mock_answer_bindings import MOCK_ANSWER_SLOTS
from tests.unit.test_form_match_provenance_receipt_131 import (
    _analysis_for,
    _synthetic_witness,
)

_LABELS = {"name": "Name", "email": "Email", "resume": "Resume",
           "cover_letter": "Cover letter", **MOCK_ANSWER_SLOTS}
_SPECS = [{"field_id": key, "label": label} for key, label in _LABELS.items()]
_SELECTORS = {key: "#ashby-" + key.replace("_", "-") for key in _LABELS}


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser.new_page()
        finally:
            browser.close()


def _markup(analysis, tier):
    controls = []
    for field in analysis["fields"]:
        name = field["name"]
        label = field["aria_label"]
        input_type = field["input_type"] or "text"
        attrs = f'required name="{name}" type="{input_type}"'
        if name == "name" and tier != "STABLE_ADAPTER_SELECTORS":
            if tier == "LABELS":
                controls.append(f'<label>{label}<input {attrs}></label>')
            elif tier == "ARIA_ROLES":
                controls.append(f'<input {attrs} aria-label="{label}">')
            elif tier == "SEMANTIC_DOM":
                controls.append(f'<input {attrs}>')
            else:
                raise AssertionError(tier)
            continue
        controls.append(
            f'<input id="ashby-{name.replace("_", "-")}" {attrs} '
            f'aria-label="{label}">'
        )
    return (
        '<form method="post" enctype="multipart/form-data" '
        'action="/ats/native/ashby/B/dry-run">'
        + "".join(controls)
        + "</form>"
    )


@pytest.mark.parametrize(
    "tier",
    [
        "STABLE_ADAPTER_SELECTORS",
        "LABELS",
        "ARIA_ROLES",
        "SEMANTIC_DOM",
    ],
)
def test_native_fallback_transition_persists_bound_receipt(tmp_path, page, tier):
    analysis = _analysis_for("ashby")
    page.set_content(_markup(analysis, tier))
    template = page.content()
    controls = extract_form_match_controls(page, selector_contract=_SELECTORS)
    result = match_form_fields(_SPECS, controls)
    assert result["status"] == "PASS"
    decisions = tuple(
        (row["field_id"], row["status"], row["tier"], row["control_id"], row["reason"])
        for row in result["fields"]
    )
    witness = _synthetic_witness(tmp_path, analysis=analysis, template=template)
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
            template=template,
            analysis=analysis,
            implementation_revision_before=revision,
            implementation_revision_after=revision,
            observed_at_utc=witness["observed_at"],
            attempt_id=witness["attempt_id"],
            request_id=witness["request_id"],
            control_required={key: True for key in FIELD_KEYS},
            selection_decisions=decisions,
        )
        with store.engine.begin() as connection:
            connection.execute(update(m.operations).where(
                m.operations.c.id == witness["request_id"],
            ).values(state="COMPLETED"))
            connection.execute(update(m.attempts).where(
                m.attempts.c.id == witness["attempt_id"],
            ).values(state="DRY_RUN_COMPLETE"))
    finally:
        store.engine.dispose()

    reopened = Store(store.url)
    try:
        receipt = read_current_adapter_evidence(
            reopened, witness["application_id"], witness["attempt_id"],
        )
        assert receipt is not None
        provenance = read_selection_provenance(
            reopened, witness["application_id"], witness["attempt_id"],
        )
        assert provenance is not None
        rows = {row["field_key"]: row for row in provenance["fields"]}
        assert rows["name"]["tier"] == tier
        assert rows["name"]["control_id"] == "control-0"
        assert all(
            rows[key]["tier"] == "STABLE_ADAPTER_SELECTORS"
            for key in FIELD_KEYS if key != "name"
        )
        assert provenance["fields"] == sorted([
            {"field_key": row[0], "status": row[1], "tier": row[2],
             "control_id": row[3], "reason": row[4]}
            for row in decisions
        ], key=lambda row: row["field_key"])
        serialized = json.dumps(
            {"receipt": receipt, "provenance": provenance}, sort_keys=True)
        assert "Approved fixture answer" not in serialized
    finally:
        reopened.engine.dispose()
