"""Reachable provider-neutral confirmation detection and four-field capture checks."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.confirmation_recovery import ACTION
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.test_spine import PROFILE


class ConfirmationDetectionCaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-confirmation-144-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        self.app_id = prepare(self.store, self.store.jobs("fixture")[0]["id"],
                              "fixture", self.root)
        self.store.transition(self.app_id, ["PREPARED"], "FILLING", "NAVIGATE")
        self.store.transition(self.app_id, ["FILLING"], "READY_TO_SUBMIT", "VALIDATE")
        self.store.transition(self.app_id, ["READY_TO_SUBMIT"], "SUBMITTING")
        self.store.transition(self.app_id, ["SUBMITTING"], "SUBMISSION_UNCONFIRMED")
        self.route_id = self.store.application(self.app_id)["route_id"]
        with self.store.engine.connect() as connection:
            self.route = dict(connection.execute(select(m.routes).where(
                m.routes.c.id == self.route_id)).mappings().one())
        self.client = TestClient(create_app(
            self.store, self.origin, self.root, "redis://127.0.0.1:1/0",
            operation_mode="FIXTURE"))
        self.path = f"/profiles/fixture/applications/{self.app_id}/confirmation-check"

    def tearDown(self):
        self.client.close()
        self.fixture.__exit__(None, None, None)
        self.store.engine.dispose()
        self.temp.cleanup()

    def publish_fixture_receipt(self):
        response = httpx.post(
            self.origin + "/ats/submit/" + self.route["requisition"],
            data={
                "application_id": self.app_id,
                "answer": "Controlled fictional test application.",
                "confirmed": "yes",
            },
            trust_env=False,
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_confirmation_check_reports_detected_indicators_without_exposing_capture_text(self):
        self.publish_fixture_receipt()

        response = self.client.post(self.path, json={"request_id": "detect-capture"})

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "CONFIRMED")
        self.assertTrue(body["provider_receipt_verified"])
        self.assertEqual(body["application_state"], "CONFIRMED")
        self.assertEqual(body["detected_confirmation_indicators"], [
            "thank you for applying", "application received", "application reference",
        ])
        # The public result keeps the privacy-bounded two-field receipt view.
        self.assertEqual(set(body["confirmation"]), {"reference_number", "timestamp"})
        for private in (self.origin, "Thank you for applying", "Application received"):
            self.assertNotIn(private, response.text)

        latest = self.client.get(self.path + "/latest")
        self.assertEqual(latest.status_code, 200, latest.text)
        self.assertEqual(latest.json()["result"], {**body, "replayed": True})
        with self.store.engine.connect() as connection:
            payloads = list(connection.execute(select(m.audit.c.payload).where(
                m.audit.c.action == ACTION)).scalars())
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["result"]["detected_confirmation_indicators"], [
            "thank you for applying", "application received", "application reference",
        ])

    def test_negated_or_incomplete_receipt_fails_provider_neutral_capture_validation(self):
        base = {
            "application_id": self.app_id,
            "requisition": self.route["requisition"],
            "receipt": "MOCK-capture-144",
            "timestamp": "2026-11-09T15:00:00+00:00",
            "confirmation_url": self.origin + "/ats/submit/" + self.route["requisition"],
            "confirmation_text": (
                "Welcome. Thank you for applying. Application received. "
                "Application reference: MOCK-capture-144"
            ),
            "reference_number": "MOCK-capture-144",
            "submission_count": 1,
        }

        def assert_refused(receipt, request_id):
            with patch("services.applications.mock_adapter._receipt",
                       return_value=dict(receipt)):
                response = self.client.post(self.path, json={"request_id": request_id})
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["status"], "NO_VERIFIED_RECEIPT")
            self.assertFalse(body["provider_receipt_verified"])
            self.assertIsNone(body["confirmation"])
            self.assertEqual(body["detected_confirmation_indicators"], [])
            self.assertEqual(self.store.application(self.app_id)["state"],
                             "SUBMISSION_UNCONFIRMED")

        negated = {**base, "confirmation_text": (
            "Your application is still being processed. MOCK-capture-144"
        )}
        assert_refused(negated, "negated-1")
        missing_url = {key: value for key, value in base.items()
                       if key != "confirmation_url"}
        assert_refused(missing_url, "missing-url-1")
        missing_reference = {key: value for key, value in base.items()
                             if key != "reference_number"}
        assert_refused(missing_reference, "missing-ref-1")
        assert_refused({**base, "confirmation_text": (
            "Your application has not yet been confirmed. Thank you for applying. "
            "Application reference: MOCK-capture-144"
        )}, "not-yet-confirmed-1")
        assert_refused({**base, "confirmation_text": (
            "Application received. Unfortunately, you were not selected. "
            "Application reference: MOCK-capture-144"
        )}, "not-selected-1")
        assert_refused({**base, "confirmation_text": (
            "Thank you for applying to our newsletter. "
            "Application reference: MOCK-capture-144"
        )}, "newsletter-1")
        assert_refused({**base, "confirmation_text": (
            "FAQ: What does Application received mean? "
            "Application reference: MOCK-capture-144"
        )}, "faq-1")
        assert_refused({
            **base,
            "reference_number": "applying",
            "confirmation_text": "Thank you for applying. Application reference: applying",
        }, "generic-ref-1")
        assert_refused({**base, "confirmation_text": (
            "Thank you for applying. Application received. MOCK-capture-144"
        )}, "unlabelled-ref-1")
        assert_refused({**base, "confirmation_text": (
            "Thank you for applying. Application reference: MOCK-capture-144. "
            "Confirmation ID: OTHER-999."
        )}, "ambiguous-ref-1")

    def test_surrounding_page_text_capture_is_accepted_via_provider_neutral_detector(self):
        receipt = {
            "application_id": self.app_id,
            "requisition": self.route["requisition"],
            "receipt": "MOCK-capture-144",
            "timestamp": "2026-11-09T15:00:00Z",
            "confirmation_url": self.origin + "/ats/submit/" + self.route["requisition"],
            "confirmation_text": (
                "Your submission is complete.\n"
                "Thank you for applying to our team!\n"
                "Application reference: MOCK-capture-144\n"
            ),
            "reference_number": "MOCK-capture-144",
            "submission_count": 1,
        }

        with patch("services.applications.mock_adapter._receipt",
                   return_value=dict(receipt)):
            response = self.client.post(self.path, json={"request_id": "surrounding-1"})

        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["status"], "CONFIRMED")
        self.assertTrue(body["provider_receipt_verified"])
        self.assertEqual(body["detected_confirmation_indicators"], [
            "thank you for applying", "application reference",
        ])
        self.assertEqual(self.store.application(self.app_id)["confirmation"], receipt)


if __name__ == "__main__":
    unittest.main()
