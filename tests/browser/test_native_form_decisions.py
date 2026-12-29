"""Owned ATS matching decisions, with no network, interaction or applicant data."""

import json

import pytest
from playwright.sync_api import sync_playwright

from services.applications import owned_ats_execution as native
from services.applications.owned_ats_fixture import OwnedATSFixtureError


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            yield browser.new_page()
        finally:
            browser.close()


def review(page, markup, provider="greenhouse"):
    page.set_content(f"<form>{markup}</form>")
    adapter = native._adapter({"provider": provider})
    result = native.review_native_form_matches(page, adapter, check=lambda: None)
    assert set(result) == {"status", "fields"}
    assert all(set(row) == {"field_id", "tier", "status", "reason", "control_id"}
               for row in result["fields"])
    assert "PRIVATE" not in json.dumps(result)
    return result


@pytest.mark.parametrize("markup", [
    '<label>Social Security number PRIVATE<input name="email"></label>',
    '<input name="email" aria-describedby="hint"><span id="hint">Social Security number PRIVATE</span>',
    '<section><h2>Social Security number PRIVATE</h2><input name="email"></section>',
    '<fieldset><legend>Social Security number PRIVATE</legend><input name="email"></fieldset>',
    '<select name="email"><option value="PRIVATE">Social Security number PRIVATE</option></select>',
    '<input name="email" type="password" value="PRIVATE">',
    '<input id="Social Security number PRIVATE" name="email">',
    '<input name="email" placeholder="Social Security number PRIVATE">',
    '<input name="email" aria-label="Social Security number PRIVATE">',
    '<input id="email" name="Social Security number PRIVATE">',
])
def test_each_signal_can_hold_a_match_without_retaining_text(page, markup):
    baseline = markup.replace("Social Security number PRIVATE", "Neutral PRIVATE").replace(
        'type="password"', 'type="text"')
    assert baseline != markup
    for html, expected in [(baseline, "MATCHED"), (markup, "MANUAL_REVIEW_REQUIRED")]:
        row = next(row for row in review(page, html)["fields"] if row["field_id"] == "email")
        assert row["status"] == expected
        if expected != "MATCHED":
            assert row["reason"] in {"CREDENTIAL_FIELD", "SENSITIVE_FIELD"}
            assert row["control_id"] is None


@pytest.mark.parametrize("provider", ["greenhouse", "lever", "ashby"])
@pytest.mark.parametrize("tier,markup", [
    ("STABLE_ADAPTER_SELECTORS", '<input id="ashby-email" name="email">'),
    ("LABELS", '<label>Email<input></label>'),
    ("ARIA_ROLES", '<input aria-label="Email">'),
    ("SEMANTIC_DOM", '<input id="email">'),
    ("SURROUNDING_TEXT", '<span id="tip">Email</span><input aria-describedby="tip">'),
    ("CONTROLLED_FUZZY", '<input placeholder="Approved fixture answr">'),
])
def test_native_tiers_and_ambiguity_stop(page, provider, tier, markup):
    key = "fixture_question" if tier == "CONTROLLED_FUZZY" else "email"
    for duplicate in (False, True):
        second = markup.replace('id="tip"', 'id="tip2"').replace('by="tip"', 'by="tip2"')
        result = review(page, markup + (second if duplicate else ""), provider)
        row = next(item for item in result["fields"] if item["field_id"] == key)
        assert row["tier"] == tier
        if duplicate:
            assert row["status"] == "MANUAL_REVIEW_REQUIRED"
            assert row["reason"] in {"AMBIGUOUS_MATCH", "AMBIGUOUS_FUZZY_MATCH"}
            assert row["control_id"] is None
        else:
            assert row["status"] == "MATCHED"


@pytest.mark.parametrize("markup", [
    '<span>Email</span><input>',
    '<h2 id="tip">Email</h2><input aria-labelledby="tip">',
    '<fieldset><legend id="tip">Email</legend><input aria-describedby="tip"></fieldset>',
    '<label><textarea>PRIVATE Email</textarea></label>',
])
def test_context_does_not_supply_an_untrusted_match(page, markup):
    result = review(page, markup)
    assert result["status"] == "REVIEW_REQUIRED"
    assert all(row["control_id"] is None for row in result["fields"])


@pytest.mark.parametrize("provider", ["greenhouse", "lever", "ashby"])
def test_absent_owned_signals_hold_tier7_without_ocr_or_interaction(page, provider, monkeypatch):
    from services.applications import form_ocr

    def forbidden(*args, **kwargs):
        raise AssertionError("OCR and submission paths must not run for absent signals")

    monkeypatch.setattr(form_ocr, "execute_form_ocr", forbidden)
    monkeypatch.setattr(form_ocr, "local_form_ocr_capability", forbidden)
    monkeypatch.setattr(native, "record_mock_application_submitted", forbidden)
    route = {"provider": provider, "path": "/ats/native/" + provider + "/A"}
    action = route["path"] + ("/dry-run" if provider == "ashby" else "/submit")
    submit_button = ("" if provider == "ashby"
                     else '<button type="submit">Submit owned fixture</button>')
    page.set_content(
        f'<form method="post" enctype="multipart/form-data" action="{action}">'
        '<input name="opaque_control" type="text" value="UNCHANGED">'
        f"{submit_button}</form>"
    )
    page.evaluate("""() => {
        window.__owned = {interaction: false, submit: false};
        const form = document.querySelector("form");
        form.addEventListener("submit", () => { window.__owned.submit = true; });
        const button = form.querySelector("button");
        if (button) button.addEventListener("click", () => {
            window.__owned.interaction = true;
        });
        form.querySelector("input").addEventListener("input", () => {
            window.__owned.interaction = true;
        });
    }""")
    adapter = native._adapter({"provider": provider})
    result = native.review_native_form_matches(page, adapter, check=lambda: None)
    assert set(result) == {"status", "fields"}
    assert result["status"] == "REVIEW_REQUIRED"
    assert result["fields"]
    assert all(set(row) == {"field_id", "tier", "status", "reason", "control_id"}
               for row in result["fields"])
    assert all(row["tier"] == "VISUAL_OCR_FALLBACK"
               and row["status"] == "MANUAL_REVIEW_REQUIRED"
               and row["reason"] == "OCR_FALLBACK_UNAVAILABLE"
               and row["control_id"] is None
               for row in result["fields"])
    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_FORM_REVIEW_REQUIRED"):
        native._observe(page, route, lambda: None)
    assert page.locator('[name="opaque_control"]').input_value() == "UNCHANGED"
    assert page.url == "about:blank"
    assert page.evaluate("window.__owned") == {"interaction": False, "submit": False}


@pytest.mark.parametrize("provider", ["greenhouse", "lever", "ashby"])
def test_review_stops_native_observation_before_fill(page, provider):
    route = {"provider": provider, "path": "/ats/native/" + provider + "/B"}
    action = route["path"] + ("/dry-run" if provider == "ashby" else "/submit")
    controls = "".join(
        f'<input required name="{name}" aria-label="{label}" '
        f'type="{"file" if name in ("resume", "cover_letter") else "text"}">'
        for name, label in native._LABELS.items()
    )
    page.set_content(f'<form method="post" enctype="multipart/form-data" action="{action}">'
                     f'{controls}<span id="hint">Social Security number PRIVATE</span></form>')
    _, _, observation, _ = native._observe(page, route, lambda: None)
    assert "PRIVATE" not in json.dumps(observation)
    page.locator('[name=email]').evaluate("el => el.setAttribute('aria-describedby', 'hint')")
    with pytest.raises(OwnedATSFixtureError, match="OWNED_ATS_FORM_REVIEW_REQUIRED"):
        native._observe(page, route, lambda: None)
    assert page.locator('[name=email]').input_value() == ""


def test_label_ambiguity_beats_unique_aria_and_semantic_fallback(page):
    result = review(page, """
        <label>Email<input></label><label>Email<input></label>
        <input aria-label="Email" id="email">
    """)
    email = next(row for row in result["fields"] if row["field_id"] == "email")
    assert email == {"field_id": "email", "tier": "LABELS", "reason": "AMBIGUOUS_MATCH",
                     "status": "MANUAL_REVIEW_REQUIRED", "control_id": None}


def test_linked_description_still_holds_when_labelledby_wins(page):
    result = review(page, """
        <span id="title">Email</span><span id="hint">Social Security number PRIVATE</span>
        <input aria-labelledby="title" aria-describedby="hint">
    """)
    email = next(row for row in result["fields"] if row["field_id"] == "email")
    assert email["tier"] == "SURROUNDING_TEXT"
    assert email["reason"] == "SENSITIVE_FIELD"
    assert email["control_id"] is None


def test_revision_binds_matching_script(monkeypatch):
    from services.applications import adapter_evidence_receipts, form_matching_wiring

    adapter = native._adapter({"provider": "greenhouse"})
    revision = adapter_evidence_receipts._readback_implementation_revision
    before = revision(adapter.provider, adapter)
    monkeypatch.setattr(form_matching_wiring, "_MATCH_CONTROL_SCRIPT", "changed")
    assert before != revision(adapter.provider, adapter)
