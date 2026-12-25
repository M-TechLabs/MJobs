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


if __name__ == "__main__":
    unittest.main()
