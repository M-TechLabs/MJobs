"""Mounted native fallback-transition provenance for MJ-REQ-130 / #131.

Uses real headless Chromium DOM extraction, the real Ashby ordered matcher and
the real native observation/receipt path with a synthetic SQLite witness on
ephemeral loopback only; no network, submission or applicant data is used.
"""
import json
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright
from sqlalchemy import update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications import owned_ats_execution as execution
from services.applications.adapter_evidence_receipts import (
    _implementation_revision,
    read_current_adapter_evidence,
    record_adapter_evidence,
)
from services.applications.form_match_provenance_receipt import (
    FIELD_KEYS,
    read_selection_provenance,
)
from tests.unit.test_form_match_provenance_receipt_131 import (
    _analysis_for,
    _synthetic_witness,
)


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
    witness = _synthetic_witness(tmp_path, analysis=analysis, template=template)
    store = witness["store"]
    try:
        adapter = SimpleNamespace(
            provider="ashby",
            analyze_page=lambda _page, check=None: analysis,
        )
        snapshots = []
        observed_template, observed_analysis, observed, control_required = (
            execution._observe(
                page, witness["native"], lambda: None, adapter=adapter,
                decision_sink=snapshots.append,
            )
        )
        assert observed_template == template
        assert observed_analysis == analysis
        assert len(snapshots) == 1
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
            observed=observed,
            template=observed_template,
            analysis=observed_analysis,
            implementation_revision_before=revision,
            implementation_revision_after=revision,
            observed_at_utc=witness["observed_at"],
            attempt_id=witness["attempt_id"],
            request_id=witness["request_id"],
            control_required=control_required,
            selection_decisions=snapshots[0],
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
        serialized = json.dumps(
            {"receipt": receipt, "provenance": provenance}, sort_keys=True)
        assert "Approved fixture answer" not in serialized
    finally:
        reopened.engine.dispose()
