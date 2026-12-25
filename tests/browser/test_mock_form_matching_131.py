"""Ordered form-matching wiring exercised on the controlled mock ATS fixture."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.form_matching_wiring import (
    extract_form_match_controls,
    match_form_fields,
)
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE


class MockFormMatchingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = Store(f"sqlite:///{(self.root / 'form-matching.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)

    def tearDown(self):
        self.store.engine.dispose()
        self.directory.cleanup()

    def prepared(self, origin):
        discover(self.store, origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        application_id = prepare(self.store, job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, application_id, origin)
        return application_id

    def matching_events(self, application_id):
        with self.store.engine.connect() as connection:
            return list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.entity_id == application_id,
                m.audit.c.action == "APPLICATION_FORM_MATCHING",
            ).order_by(m.audit.c.timestamp.asc(), m.audit.c.id.asc())).scalars().all())

    def test_mock_extracts_matches_and_fills_without_label_locators(self):
        from playwright.sync_api import Page

        with fixture_server() as origin:
            app_id = self.prepared(origin)
            with patch.object(Page, "get_by_label",
                              side_effect=AssertionError("label locator must not be used")):
                result = apply_mock(self.store, app_id, origin, self.root)

            self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
            events = self.matching_events(app_id)
            self.assertEqual([event["page"] for event in events], ["main", "review"])
            for event in events:
                self.assertEqual(set(event), {"page", "status", "reason", "fields"})
                self.assertEqual(event["status"], "PASS")
                self.assertIsNone(event["reason"])
                self.assertTrue(event["fields"])
                for row in event["fields"]:
                    self.assertEqual(row["status"], "MATCHED")
                    self.assertEqual(row["tier"], "STABLE_ADAPTER_SELECTORS")
                    self.assertIsNone(row["reason"])
                    self.assertIsNotNone(row["control_id"])
                serialized = json.dumps(event)
                self.assertNotIn(PROFILE["name"], serialized)
                self.assertNotIn(PROFILE["email"], serialized)
                for answer in PROFILE["answers"]:
                    self.assertNotIn(answer["text"], serialized)
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})

    def test_mock_fallback_order_without_most_stable_selectors(self):
        with fixture_server() as origin:
            app_id = self.prepared(origin)
            with patch("services.applications.mock_adapter.MOCK_FORM_MATCH_SELECTORS",
                       {"name": 'input[name="name"]'}):
                result = apply_mock(self.store, app_id, origin, self.root)

            self.assertEqual(result["state"], "DRY_RUN_COMPLETE")
            tiers = {
                row["field_id"]: row["tier"]
                for event in self.matching_events(app_id)
                for row in event["fields"]
            }
            self.assertEqual(tiers["name"], "STABLE_ADAPTER_SELECTORS")
            for field_id in (
                    "email", "resume", "cover-letter", "supporting_documents",
                    "country", "reviewed", "application-id", "fixture_question",
                    "confirmed"):
                self.assertEqual(tiers[field_id], "LABELS", field_id)
            self.assertEqual(tiers["remote"], "SEMANTIC_DOM")

    def test_mock_ambiguous_evidence_fails_closed_before_fill(self):
        from playwright.sync_api import Locator, Page

        with fixture_server() as origin:
            app_id = self.prepared(origin)
            with patch("services.applications.mock_adapter.MOCK_FORM_MATCH_SELECTORS",
                       {"email": "form input"}):
                with patch.object(Page, "get_by_label",
                                  side_effect=AssertionError("label locator must not be used")):
                    with patch.object(Locator, "fill",
                                      side_effect=AssertionError("fill must not run")):
                        result = apply_mock(self.store, app_id, origin, self.root)

            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            self.assertIn("FORM_MATCHING_AMBIGUOUS_MATCH", result["trace"])
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            events = self.matching_events(app_id)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["status"], "REVIEW_REQUIRED")
            self.assertEqual(events[0]["reason"], "AMBIGUOUS_MATCH")
            email = next(row for row in events[0]["fields"] if row["field_id"] == "email")
            self.assertEqual(email["status"], "MANUAL_REVIEW_REQUIRED")
            self.assertEqual(email["tier"], "STABLE_ADAPTER_SELECTORS")
            self.assertEqual(email["reason"], "AMBIGUOUS_MATCH")
            self.assertIsNone(email["control_id"])

    def test_mock_absent_non_visual_evidence_fails_closed_without_ocr(self):
        from playwright.sync_api import Locator
        import services.applications.mock_adapter as adapter

        real_extract = adapter.extract_form_match_controls

        def hide_reviewed_evidence(page, *, selector_contract=None, check=None):
            controls = real_extract(
                page, selector_contract=selector_contract, check=check)
            altered = []
            for control in controls:
                if control.get("name") == "reviewed":
                    control = {
                        **control,
                        "name": "unrelated",
                        "id": None,
                        "placeholder": None,
                        "aria_label": None,
                        "role": None,
                        "labels": [],
                        "nearby_text": None,
                        "section_heading": None,
                        "fieldset_legend": None,
                        "adapter_fields": [],
                    }
                altered.append(control)
            return altered

        with fixture_server() as origin:
            app_id = self.prepared(origin)
            with patch("services.applications.mock_adapter.MOCK_FORM_MATCH_SELECTORS", {}):
                with patch("services.applications.mock_adapter.extract_form_match_controls",
                           hide_reviewed_evidence):
                    with patch.object(Locator, "fill",
                                      side_effect=AssertionError("fill must not run")):
                        result = apply_mock(self.store, app_id, origin, self.root)

            self.assertEqual(result["state"], "REVIEW_REQUIRED")
            self.assertIn("FORM_MATCHING_OCR_FALLBACK_UNAVAILABLE", result["trace"])
            self.assertEqual(httpx.get(origin + "/_test/request-counts").json(),
                             {"review": 0, "submit": 0})
            self.assertEqual(httpx.get(origin + "/ats/receipts/" + app_id).json(),
                             {"status": "not_found"})
            events = self.matching_events(app_id)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["status"], "REVIEW_REQUIRED")
            self.assertEqual(events[0]["reason"], "OCR_FALLBACK_UNAVAILABLE")
            reviewed = next(
                row for row in events[0]["fields"] if row["field_id"] == "reviewed")
            self.assertEqual(reviewed["status"], "MANUAL_REVIEW_REQUIRED")
            self.assertEqual(reviewed["tier"], "VISUAL_OCR_FALLBACK")
            self.assertEqual(reviewed["reason"], "OCR_FALLBACK_UNAVAILABLE")
            self.assertIsNone(reviewed["control_id"])


class ExplicitNearbyTextBrowserTests(unittest.TestCase):
    """Headless browser checks for explicit-association nearby text (2026-12-25 decision)."""

    def _extract_and_match(self, html, field_specs):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(html)
                controls = extract_form_match_controls(page)
                return controls, match_form_fields(field_specs, controls)
            finally:
                browser.close()

    def test_explicit_aria_labelledby_matches_single_control(self):
        html = """
        <form>
          <div>
            <span id="ctx-a">Additional context</span>
            <input name="field_a" aria-labelledby="ctx-a">
          </div>
          <div>
            <span id="ctx-b">Other note</span>
            <input name="field_b" aria-labelledby="ctx-b">
          </div>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertEqual(controls[0]["nearby_text"], "Additional context")
        self.assertEqual(controls[1]["nearby_text"], "Other note")
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["fields"][0]["status"], "MATCHED")
        self.assertEqual(result["fields"][0]["tier"], "SURROUNDING_TEXT")
        self.assertEqual(result["fields"][0]["control_id"], "control-0")

    def test_explicit_aria_describedby_matches_single_control(self):
        html = """
        <form>
          <div>
            <input name="field_a" aria-describedby="desc-a">
            <p id="desc-a">Additional context</p>
          </div>
          <div>
            <input name="field_b" aria-describedby="desc-b">
            <p id="desc-b">Unrelated detail</p>
          </div>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertEqual(controls[0]["nearby_text"], "Additional context")
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["fields"][0]["status"], "MATCHED")
        self.assertEqual(result["fields"][0]["tier"], "SURROUNDING_TEXT")
        self.assertEqual(result["fields"][0]["control_id"], "control-0")

    def test_explicit_wrapping_and_for_labels_match_labels_tier(self):
        html = """
        <form>
          <label>Full name <input name="a"></label>
          <label for="email_box">Email Address</label>
          <input id="email_box" name="b">
        </form>
        """
        _, result = self._extract_and_match(
            html,
            [
                {"field_id": "full_name", "label": "Full name"},
                {"field_id": "email", "label": "Email Address"},
            ],
        )

        self.assertEqual(result["status"], "PASS")
        by_id = {row["field_id"]: row for row in result["fields"]}
        self.assertEqual(by_id["full_name"]["tier"], "LABELS")
        self.assertEqual(by_id["full_name"]["control_id"], "control-0")
        self.assertEqual(by_id["email"]["tier"], "LABELS")
        self.assertEqual(by_id["email"]["control_id"], "control-1")

    def test_loose_surrounding_text_is_ignored_and_left_for_user(self):
        html = """
        <form>
          <div class="row">
            <span>Additional context</span>
            <input name="unlinked_box">
          </div>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_shared_aria_describedby_fails_closed(self):
        html = """
        <form>
          <p id="shared-desc">Additional context</p>
          <input name="box_a" aria-describedby="shared-desc">
          <input name="box_b" aria-describedby="shared-desc">
        </form>
        """
        _, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "AMBIGUOUS_MATCH")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(result["fields"][0]["tier"], "SURROUNDING_TEXT")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_duplicate_id_target_fails_closed(self):
        html = """
        <form>
          <span id="dup">Additional context</span>
          <span id="dup">Different field</span>
          <input name="box_a" aria-describedby="dup">
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_multi_control_container_ref_fails_closed(self):
        html = """
        <form>
          <div id="multi">
            Additional context
            <input name="box_a" aria-describedby="multi">
            <input name="box_b">
          </div>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_unlinked_sibling_never_steals_match(self):
        html = """
        <form>
          <div>
            <span>Additional context</span>
            <input name="wrong_box">
          </div>
          <div>
            <span id="phone-lbl">Work Phone</span>
            <input name="phone_box" aria-labelledby="phone-lbl">
          </div>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(controls[1]["nearby_text"], "Work Phone")
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_missing_aria_idref_leaves_field_for_user(self):
        html = """
        <form>
          <input name="box_a" aria-describedby="does-not-exist">
          <span>Additional context</span>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_section_heading_does_not_match(self):
        html = """
        <form>
          <section>
            <h2>Additional context</h2>
            <input name="wrong_box">
          </section>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(result["fields"][0]["tier"], "VISUAL_OCR_FALLBACK")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_fieldset_legend_does_not_match(self):
        html = """
        <form>
          <fieldset>
            <legend>Additional context</legend>
            <input name="wrong_box">
          </fieldset>
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertEqual(result["fields"][0]["tier"], "VISUAL_OCR_FALLBACK")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_self_reference_plus_valid_idref_fails_closed(self):
        html = """
        <form>
          <span id="valid-lbl">Additional context</span>
          <input id="self-box" name="wrong_box" aria-labelledby="self-box valid-lbl">
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        self.assertIsNone(controls[0]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_wrong_box_referenced_form_control_target_fails_closed(self):
        html = """
        <form>
          <select id="other-select" name="other_select">
            <option>Additional context</option>
          </select>
          <textarea id="other-textarea" name="other_textarea">Additional context</textarea>
          <input name="box_from_select" aria-describedby="other-select">
          <input name="box_from_textarea" aria-labelledby="other-textarea">
        </form>
        """
        controls, result = self._extract_and_match(
            html, [{"field_id": "custom_note", "label": "Additional context"}])

        by_name = {control["name"]: control for control in controls}
        self.assertIsNone(by_name["box_from_select"]["nearby_text"])
        self.assertIsNone(by_name["box_from_textarea"]["nearby_text"])
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "OCR_FALLBACK_UNAVAILABLE")
        self.assertEqual(result["fields"][0]["status"], "MANUAL_REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])


if __name__ == "__main__":
    unittest.main()
