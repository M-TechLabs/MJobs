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
    FormMatchEvidenceError,
    extract_form_match_controls,
    match_form_fields,
)
from services.applications.mock_adapter import apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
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
        job = next(row for row in self.store.jobs() if row["requisition"] == "B")
        return prepare(self.store, job["id"], "fixture", self.root)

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


class SurroundingTextExtractionTests(unittest.TestCase):
    def test_extracts_nearby_text_and_matches_surrounding_text_tier(self):
        from playwright.sync_api import sync_playwright

        markup = """<!doctype html><html><body>
        <form method="post" action="/synthetic">
          <div>
            <p>Mailing address</p>
            <input name="mailing" type="text">
          </div>
          <div>
            <label for="named">Full name</label>
            <input id="named" name="named" type="text" value="Private Person">
          </div>
          <div>
            <span>Phone number</span>
            <div><input name="legacy-field-2" type="tel"></div>
          </div>
          <div><input name="unprobed" type="text"></div>
          <label>Wrapped label<input name="wrapped" type="text"></label>
        </form>
        </body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(markup)
                controls = extract_form_match_controls(page)
            finally:
                browser.close()

        by_name = {control["name"]: control for control in controls}
        self.assertEqual(by_name["mailing"]["nearby_text"], "Mailing address")
        self.assertEqual(by_name["mailing"]["labels"], [])
        self.assertEqual(by_name["named"]["labels"], ["Full name"])
        self.assertIsNone(by_name["named"]["nearby_text"])
        self.assertEqual(by_name["legacy-field-2"]["nearby_text"], "Phone number")
        self.assertIsNone(by_name["unprobed"]["nearby_text"])
        self.assertEqual(by_name["wrapped"]["labels"], ["Wrapped label"])
        self.assertIsNone(by_name["wrapped"]["nearby_text"])
        self.assertNotIn("Private Person", json.dumps(controls))

        result = match_form_fields(
            [
                {"field_id": "mailing_address", "label": "Mailing address"},
                {"field_id": "full_name", "label": "Full name"},
                {"field_id": "phone_number", "label": "Phone number"},
            ],
            controls,
        )
        self.assertEqual(result["status"], "PASS")
        rows = {row["field_id"]: row for row in result["fields"]}
        self.assertEqual(rows["mailing_address"]["tier"], "SURROUNDING_TEXT")
        self.assertEqual(rows["mailing_address"]["control_id"], "control-0")
        self.assertEqual(rows["full_name"]["tier"], "LABELS")
        self.assertEqual(rows["full_name"]["control_id"], "control-1")
        self.assertEqual(rows["phone_number"]["tier"], "SURROUNDING_TEXT")
        self.assertEqual(rows["phone_number"]["control_id"], "control-2")

    def test_ambiguous_surrounding_text_fails_closed(self):
        from playwright.sync_api import sync_playwright

        markup = """<!doctype html><html><body>
        <form method="post" action="/synthetic">
          <div><p>Repeated prompt</p><input name="first"></div>
          <div><p>Repeated prompt</p><input name="second"></div>
        </form>
        </body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(markup)
                controls = extract_form_match_controls(page)
            finally:
                browser.close()

        result = match_form_fields(
            [{"field_id": "repeated", "label": "Repeated prompt"}],
            controls,
        )
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertEqual(result["reason"], "AMBIGUOUS_MATCH")
        self.assertEqual(result["fields"][0]["tier"], "SURROUNDING_TEXT")
        self.assertIsNone(result["fields"][0]["control_id"])

    def test_nearby_text_does_not_bleed_between_controls_or_across_sections(self):
        from playwright.sync_api import sync_playwright

        markup = """<!doctype html><html><body>
        <form method="post" action="/synthetic">
          <input name="first" type="text">
          <span>Second field hint</span>
          <input name="second" type="text">
          <p>Before section</p>
          <section><input name="inside" type="text"></section>
          <p>After section</p>
        </form>
        </body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(markup)
                controls = extract_form_match_controls(page)
            finally:
                browser.close()

        by_name = {control["name"]: control for control in controls}
        self.assertIsNone(by_name["first"]["nearby_text"])
        self.assertEqual(by_name["second"]["nearby_text"], "Second field hint")
        self.assertIsNone(by_name["inside"]["nearby_text"])

    def test_following_wrapper_text_is_not_assigned_to_earlier_control(self):
        from playwright.sync_api import sync_playwright

        markup = """<!doctype html><html><body>
        <form method="post" action="/synthetic">
          <div><input name="first" type="text"><span>Last name</span></div>
          <input name="last" type="text">
        </form>
        </body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(markup)
                controls = extract_form_match_controls(page)
            finally:
                browser.close()

        by_name = {control["name"]: control for control in controls}
        self.assertIsNone(by_name["first"]["nearby_text"])
        self.assertIsNone(by_name["last"]["nearby_text"])
        result = match_form_fields(
            [{"field_id": "last_name", "label": "Last name"}],
            controls,
        )
        self.assertEqual(result["status"], "REVIEW_REQUIRED")
        self.assertIsNone(result["fields"][0]["control_id"])
        self.assertNotEqual(result["fields"][0]["tier"], "SURROUNDING_TEXT")

    def test_associated_label_element_children_are_excluded_from_nearby_text(self):
        from playwright.sync_api import sync_playwright

        markup = """<!doctype html><html><body>
        <form method="post" action="/synthetic">
          <label><span>Full name</span><input name="named" type="text"></label>
        </form>
        </body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(markup)
                controls = extract_form_match_controls(page)
            finally:
                browser.close()

        by_name = {control["name"]: control for control in controls}
        self.assertEqual(by_name["named"]["labels"], ["Full name"])
        self.assertIsNone(by_name["named"]["nearby_text"])

    def test_heading_and_label_barriers_inside_wrappers_block_outer_text(self):
        from playwright.sync_api import sync_playwright

        cases = {
            "heading": (
                '<form><div><h2>Section heading</h2>'
                '<input name="field" type="text"></div>'
                '<p>Outside hint</p></form>'
            ),
            "label": (
                '<form><div><label>Field label</label>'
                '<input name="field" type="text"></div>'
                '<p>Outside hint</p></form>'
            ),
            "following_label": (
                '<form><div><input name="field" type="text">'
                '<label>Next label</label></div>'
                '<p>Outside hint</p></form>'
            ),
            "heading_between_siblings": (
                '<form><div><input name="field" type="text">'
                '<h2>Intervening heading</h2><span>Trailing hint</span></div></form>'
            ),
            "label_between_siblings": (
                '<form><div><input name="field" type="text">'
                '<label>Intervening label</label><span>Trailing hint</span></div></form>'
            ),
        }
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                for name, markup in cases.items():
                    with self.subTest(case=name):
                        page.set_content(
                            "<!doctype html><html><body>" + markup + "</body></html>"
                        )
                        controls = extract_form_match_controls(page)
                        by_name = {control["name"]: control for control in controls}
                        self.assertIsNone(by_name["field"]["nearby_text"], name)
            finally:
                browser.close()

    def test_oversized_surrounding_text_fails_closed(self):
        from playwright.sync_api import sync_playwright

        markup = """<!doctype html><html><body>
        <form method="post" action="/synthetic">
          <div><p>""" + ("x" * 201) + """</p><input name="field"></div>
        </form>
        </body></html>"""
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content(markup)
                with self.assertRaises(FormMatchEvidenceError):
                    extract_form_match_controls(page)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
