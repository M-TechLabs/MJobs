"""MJ-REQ-144: a lost mock Submit acknowledgement never authorizes retry."""
from pathlib import Path
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.confirmation_recovery import reconcile_confirmation
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.integration.verified_company_fixture import verify_discovered_jobs
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE


import pytest
from tests.answer_approval_fixtures import seeded_answers_approved  # noqa: F401

pytestmark = pytest.mark.usefixtures("seeded_answers_approved")


class AmbiguousSubmitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-mjreq-144-")
        self.root = Path(self.temp.name)
        self.store = Store(f"sqlite:///{(self.root / 'test.db').as_posix()}")
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(dict(PROFILE))
        self.fixture = fixture_server()
        self.origin = self.fixture.__enter__()
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        job = next(row for row in self.store.jobs("fixture") if row["requisition"] == "B")
        self.application_id = prepare(self.store, job["id"], "fixture", self.root)
        record_mock_slot_reviews(self.store, self.application_id, self.origin)
        self.route_id = self.store.application(self.application_id)["route_id"]

    def tearDown(self):
        self.store.engine.dispose()
        self.fixture.__exit__(None, None, None)
        self.temp.cleanup()

    def _attempts(self, store=None):
        store = store or self.store
        with store.engine.connect() as connection:
            return list(connection.execute(select(m.attempts).where(
                m.attempts.c.application_id == self.application_id)).mappings())

    def test_submit_acknowledgement_loss_is_durable_and_recovered_read_only(self):
        from playwright.sync_api import sync_playwright

        submit_requests = []
        unexpected_external_requests = []
        recovery_gets = []
        unavailable_receipt_gets = []
        original_sync_playwright = sync_playwright
        expected_submit_url = self.origin + "/ats/submit/B"
        expected_receipt_url = self.origin + f"/ats/receipts/{self.application_id}"
        request_id = "mjreq144-fixture-run"
        browser_session = FixtureMockBrowserSession(
            operation_id=request_id,
            application_id=self.application_id,
            profile_id="fixture",
            origin=self.origin,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
        )

        # Intercept only the exact synthetic Submit request. Forward its raw
        # multipart body once to the existing fixture so it records the receipt,
        # then drop the browser response as a connection failure.
        @contextmanager
        def run_with_lost_ack(*args, **kwargs):
            with original_sync_playwright() as playwright:
                original_launch = playwright.chromium.launch

                def launch(*launch_args, **launch_kwargs):
                    browser = original_launch(*launch_args, **launch_kwargs)
                    original_new_context = browser.new_context

                    def new_context(*context_args, **context_kwargs):
                        context = original_new_context(*context_args, **context_kwargs)
                        original_new_page = context.new_page

                        def new_page(*page_args, **page_kwargs):
                            page = original_new_page(*page_args, **page_kwargs)

                            def guard_and_lose_ack(route):
                                request = route.request
                                parsed = urlsplit(request.url)
                                expected = urlsplit(self.origin)
                                if (parsed.scheme, parsed.netloc) != (expected.scheme, expected.netloc):
                                    unexpected_external_requests.append(request.url)
                                    route.abort("blockedbyclient")
                                    return
                                if request.url != expected_submit_url:
                                    route.continue_()
                                    return
                                submit_requests.append((request.method, request.url))
                                if request.method != "POST" or len(submit_requests) != 1:
                                    route.abort("blockedbyclient")
                                    return
                                response = httpx.post(
                                    expected_submit_url,
                                    content=request.post_data_buffer,
                                    headers={"content-type": request.headers["content-type"]},
                                    timeout=5,
                                    trust_env=False,
                                )
                                if response.status_code != 200:
                                    raise AssertionError(f"fixture submit failed: {response.status_code}")
                                route.abort("failed")

                            page.route("**/*", guard_and_lose_ack)
                            return page

                        context.new_page = new_page
                        return context

                    browser.new_context = new_context
                    return browser

                playwright.chromium.launch = launch
                try:
                    yield playwright
                finally:
                    playwright.chromium.launch = original_launch

        with patch("services.applications.mock_adapter.sync_playwright", side_effect=run_with_lost_ack):
            from playwright.sync_api import Error as PlaywrightError
            original_receipt = __import__(
                "services.applications.mock_adapter", fromlist=["_receipt"])._receipt

            def temporarily_hide_owned_receipt(client, application, requisition, **kwargs):
                url = self.origin + f"/ats/receipts/{application['id']}"
                if client.origin != self.origin or requisition != "B" or url != expected_receipt_url:
                    unexpected_external_requests.append(url)
                    raise AssertionError("receipt reconciliation escaped its bound fixture URL")
                unavailable_receipt_gets.append(url)
                return None

            with patch("services.applications.mock_adapter._receipt",
                       side_effect=temporarily_hide_owned_receipt):
                with self.assertRaises(PlaywrightError):
                    apply_mock(self.store, self.application_id, self.origin, self.root, submit=True,
                               request_id=request_id, fixture_browser_session=browser_session)

        self.assertEqual(submit_requests, [("POST", expected_submit_url)])
        self.assertEqual(unexpected_external_requests, [])
        self.assertEqual(httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
                         {"review": 1, "submit": 1})
        self.assertEqual(unavailable_receipt_gets, [expected_receipt_url])
        fixture_receipt = httpx.get(expected_receipt_url, trust_env=False).json()

        reopened = Store(self.store.url)
        try:
            saved = reopened.application(self.application_id)
            self.assertEqual(saved["state"], "SUBMISSION_UNCONFIRMED")
            self.assertEqual(saved["route_id"], self.route_id)
            first_attempts = self._attempts(reopened)
            self.assertEqual(len(first_attempts), 1)
            first_attempt_id = first_attempts[0]["id"]

            # A repeated submit request is refused without opening a browser or
            # changing attempt identity.
            from services.applications.mock_adapter import _receipt
            def temporarily_hide_owned_retry_receipt(client, application, requisition, **kwargs):
                url = self.origin + f"/ats/receipts/{application['id']}"
                if client.origin != self.origin or requisition != "B" or url != expected_receipt_url:
                    unexpected_external_requests.append(url)
                    raise AssertionError("blind retry receipt lookup escaped its bound fixture URL")
                unavailable_receipt_gets.append(url)
                return None

            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("blind retry started browser")), \
                    patch("services.applications.mock_adapter._receipt",
                          side_effect=temporarily_hide_owned_retry_receipt):
                repeated = apply_mock(reopened, self.application_id, self.origin,
                                      self.root, submit=True)
            self.assertEqual(repeated["state"], "SUBMISSION_UNCONFIRMED")
            self.assertEqual([row["id"] for row in self._attempts(reopened)], [first_attempt_id])
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
                             {"review": 1, "submit": 1})
            self.assertEqual(unavailable_receipt_gets, [expected_receipt_url, expected_receipt_url])

            # Explicit recovery performs a receipt GET only and confirms from
            # that validated receipt, with no browser or second POST.
            with patch("services.applications.mock_adapter.sync_playwright",
                       side_effect=AssertionError("recovery started browser")):
                from services.discovery.pipeline import MockClient
                original_get = MockClient.get

                def record_get(client, url):
                    recovery_gets.append(url)
                    if not url.startswith(self.origin + "/"):
                        unexpected_external_requests.append(url)
                        raise AssertionError("recovery attempted external traffic")
                    return original_get(client, url)

                with patch.object(MockClient, "get", record_get):
                    result = reconcile_confirmation(
                        reopened, "fixture", self.application_id, self.origin,
                        "mjreq144-recovery", operation_mode="FIXTURE")
            self.assertEqual(result["status"], "CONFIRMED")
            self.assertTrue(result["provider_receipt_verified"])
            self.assertEqual(result["provider_method"], "GET")
            self.assertFalse(result["browser_started"])
            self.assertFalse(result["submission_attempted"])
            confirmed = reopened.application(self.application_id)
            self.assertEqual(confirmed["state"], "CONFIRMED")
            self.assertEqual(confirmed["route_id"], self.route_id)
            self.assertEqual(confirmed["confirmation"]["receipt"], fixture_receipt["receipt"])
            self.assertEqual([row["id"] for row in self._attempts(reopened)], [first_attempt_id])
            self.assertEqual(recovery_gets, [self.origin + f"/ats/receipts/{self.application_id}"])
            self.assertEqual(unexpected_external_requests, [])
            self.assertEqual(httpx.get(self.origin + "/_test/request-counts", trust_env=False).json(),
                             {"review": 1, "submit": 1})
        finally:
            reopened.engine.dispose()
