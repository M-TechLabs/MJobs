"""Headless browser proof for #148 (MJ-REQ-147): apply through all sources submits once.

Proven strictly against the local fictional mock ATS server (fixtures/mock_server.py).
NO claim is made about real ATS vendors or live external employer submissions.
All outside network access is blocked at both the Python socket layer and the
Playwright browser context layer.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import httpx
from sqlalchemy import select

from apps.api.main import create_app
from fixtures.mock_server import fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store, identity, upsert
from services.applications.attempt_history import AttemptConflict
from services.applications.mock_adapter import FixtureMockBrowserSession, apply_mock
from services.applications.run_requests import queue_mock_run
from services.discovery.pipeline import MockClient, discover
from tests.answer_review_fixtures import (
    profile_with_exact_country_marked_ordinary,
    fixture_approvals,
)
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.tasks import execute_operation


def _is_loopback_host(host: object) -> bool:
    if not isinstance(host, str):
        return False
    normalized = host.strip().casefold()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


@contextmanager
def block_outside_network():
    """Block any non-loopback Python socket connect during the test."""
    blocked: list[object] = []
    real_connect = socket.socket.connect
    real_create_connection = socket.create_connection

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
            host = address[0]
            if not _is_loopback_host(host):
                blocked.append(address)
                raise AssertionError(f"Outside network access blocked: {address!r}")
        return real_connect(sock, address)

    def guarded_create_connection(address, *args, **kwargs):
        if isinstance(address, tuple) and address:
            host = address[0]
            if not _is_loopback_host(host):
                blocked.append(address)
                raise AssertionError(f"Outside network access blocked: {address!r}")
        return real_create_connection(address, *args, **kwargs)

    with (
        patch.object(socket.socket, "connect", guarded_connect),
        patch.object(socket, "create_connection", guarded_create_connection),
    ):
        yield blocked


def _playwright_local_guard(original_sync_playwright, expected_origin, blocked_urls, *,
                            on_submit=None):
    """Wrap sync_playwright to abort all non-local requests and optionally intercept submit."""
    expected = urlsplit(expected_origin)
    submit_requests: list[tuple[str, str]] = []

    @contextmanager
    def guarded(*args, **kwargs):
        with original_sync_playwright() as playwright:
            original_launch = playwright.chromium.launch
            original_launch_persistent = playwright.chromium.launch_persistent_context

            def wrap_context(context):
                # A page-level route takes precedence over the adapter's context
                # guard. Intercept only its validated continue_ call so even the
                # timeout fixtures exercise the real outbound authorization.
                original_route = context.route

                def register(pattern, handler, **kwargs):
                    def handle_route(route):
                        request = route.request
                        parsed = urlsplit(request.url)
                        if (parsed.scheme, parsed.netloc) != (expected.scheme, expected.netloc):
                            blocked_urls.append(request.url)
                            route.abort("blockedbyclient")
                            return
                        forward = route.continue_

                        def forward_validated():
                            if parsed.path.startswith("/ats/submit/") and request.method == "POST":
                                submit_requests.append((request.method, request.url))
                                if on_submit is not None:
                                    on_submit(route, request)
                                    return
                            forward()

                        with patch.object(route, "continue_", forward_validated):
                            handler(route)

                    return original_route(pattern, handle_route, **kwargs)

                context.route = register
                return context

            def launch(*launch_args, **launch_kwargs):
                browser = original_launch(*launch_args, **launch_kwargs)
                original_new_context = browser.new_context

                def new_context(*context_args, **context_kwargs):
                    return wrap_context(original_new_context(*context_args, **context_kwargs))

                browser.new_context = new_context
                return browser

            def launch_persistent(*persistent_args, **persistent_kwargs):
                return wrap_context(original_launch_persistent(*persistent_args, **persistent_kwargs))

            playwright.chromium.launch = launch
            playwright.chromium.launch_persistent_context = launch_persistent
            try:
                yield playwright
            finally:
                playwright.chromium.launch = original_launch
                playwright.chromium.launch_persistent_context = original_launch_persistent

    return guarded, submit_requests


class SubmitOnceAllSources148BrowserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mjobs-submit-once-148-browser-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.receipt_file = self.root / "mock-receipts.json"
        self.db_url = f"sqlite:///{(self.root / 'submit-once-148.db').as_posix()}"
        self.store = Store(self.db_url)
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        profile_with_exact_country_marked_ordinary(self.store, PROFILE)
        self.fixture = fixture_server(receipt_file=self.receipt_file)
        self.origin = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        self.env = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.db_url,
            "MJOBS_OUTPUT_DIR": str(self.root),
            "MJOBS_MOCK_ORIGIN": self.origin,
            "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_NOTIFICATIONS_ENABLED": "0",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def _seed_multi_board_job(self):
        """Discover mock jobs A & B and add 4 source listings with tracking params pointing to B."""
        discover(self.store, self.origin, "fixture")
        verify_discovered_jobs(self.store)
        jobs = self.store.jobs("fixture")
        job_a = next(job for job in jobs if job["requisition"] == "A")
        job_b = next(job for job in jobs if job["requisition"] == "B")
        # Keep A and B explicitly separate (different postings at the same employer).
        self.assertNotEqual(job_a["id"], job_b["id"])
        self.assertEqual(job_a["company_id"], job_b["company_id"])
        with self.store.engine.begin() as connection:
            alias_routes = [
                ("route-dice-b", "dice", "dice",
                 f"{self.origin}/ats/apply/B?utm_source=dice&trk=d1"),
                ("route-hiring-b", "hiringcafe", "hiringcafe",
                 f"{self.origin}/ats/apply/B?gh_src=hiringcafe&fbclid=fb1"),
                ("route-remote-b", "remoterocket", "remoterocket",
                 f"{self.origin}/ats/apply/B?lever-source=remoterocket&ref=rr1&gclid=g1"),
            ]
            for route_id, provider, tenant, url in alias_routes:
                upsert(connection, m.routes, {
                    "id": route_id,
                    "job_id": job_b["id"],
                    "company_id": job_b["company_id"],
                    "provider": provider,
                    "tenant": tenant,
                    "requisition": "B",
                    "url": url,
                })
            postings = [
                ("listing-dice-b", "dice", "dice-B",
                 "https://dice.example.invalid/jobs/dice-B",
                 f"{self.origin}/ats/apply/B?utm_source=dice&trk=d1"),
                ("listing-hiring-b", "hiringcafe", "hc-B",
                 "https://hiringcafe.example.invalid/roles/hc-B",
                 f"{self.origin}/ats/apply/B?gh_src=hiringcafe&fbclid=fb1"),
                ("listing-remote-b", "remoterocket", "rr-B",
                 "https://remoterocket.example.invalid/p/rr-B",
                 f"{self.origin}/ats/apply/B?lever-source=remoterocket&ref=rr1&gclid=g1"),
                ("listing-company-b", "company-page", "co-B",
                 f"{self.origin}/company",
                 f"{self.origin}/ats/apply/B"),
            ]
            for posting_id, source, source_job_id, source_url, app_url in postings:
                upsert(connection, m.postings, {
                    "id": posting_id,
                    "job_id": job_b["id"],
                    "source": source,
                    "source_job_id": source_job_id,
                    "source_url": source_url,
                    "application_url": app_url,
                    "raw": {"source": source, "synthetic": True},
                    "fetched_at": "2026-12-25T12:00:00Z",
                })
        return job_a, job_b

    def _prepare_all_sources_app(self, job_b, request_id):
        profile_version = self.store.profile("fixture")["version"]
        with TestClient(create_app(
            self.store, self.origin, self.root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
        )) as client:
            routes_response = client.get(f"/jobs/{job_b['id']}/routes?profile_id=fixture")
            self.assertEqual(routes_response.status_code, 200, routes_response.text)
            routes_body = routes_response.json()
            self.assertEqual(routes_body["distinct_count"], 1)
            self.assertEqual(len(routes_body["all_options"]), 1)

            payload = {
                "profile_id": "fixture",
                "job_id": job_b["id"],
                "request_id": request_id,
                "expected_profile_version": profile_version,
                "route_mode": "ALL_DISTINCT",
            }
            # Double click on "Apply through All Sources" preparation.
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(
                    lambda _: client.post("/applications", json=payload),
                    range(2),
                ))
            for response in responses:
                self.assertEqual(response.status_code, 202, response.text)
            first, second = (response.json() for response in responses)
            self.assertEqual(first["operation_id"], second["operation_id"])
            self.assertEqual(first["application_id"], second["application_id"])
            self.assertEqual(len(first["route_ids"]), 1)

        with patch(
            "workers.tasks.apply_mock",
            side_effect=AssertionError("All Sources preparation must not submit"),
        ):
            prep_result = execute_operation(first["operation_id"])
        self.assertEqual(prep_result["status"], "COMPLETED", prep_result)

        app_id = first["application_id"]
        return app_id

    def _session(self, op_id, app_id):
        return FixtureMockBrowserSession(
            operation_id=op_id,
            application_id=app_id,
            profile_id="fixture",
            origin=self.origin,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        )

    def _submit_count(self):
        return httpx.get(
            f"{self.origin}/_test/request-counts", timeout=5, trust_env=False,
        ).json()["submit"]

    def test_all_sources_double_click_two_workers_and_restart_submit_exactly_once(self):
        from playwright.sync_api import sync_playwright

        blocked_sockets: list[object] = []
        blocked_urls: list[str] = []
        with block_outside_network() as blocked_sockets:
            job_a, job_b = self._seed_multi_board_job()
            app_id = self._prepare_all_sources_app(job_b, "all-sources-prep-148")

            # Double click on submit admission produces exactly one durable operation.
            with TestClient(create_app(
                self.store, self.origin, self.root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
            )) as client:
                endpoint = f"/profiles/fixture/applications/{app_id}/mock-run"
                with ThreadPoolExecutor(max_workers=2) as pool:
                    admitted = list(pool.map(
                        lambda _: client.post(
                            endpoint,
                            json={"submit": True, "request_id": "submit-double-click-148"},
                        ),
                        range(2),
                    ))
                for response in admitted:
                    self.assertEqual(response.status_code, 202, response.text)
                bodies = [response.json() for response in admitted]
                self.assertEqual(bodies[0]["operation_id"], bodies[1]["operation_id"])
                self.assertEqual(sum(not body["replayed"] for body in bodies), 1)
                operation_id = bodies[0]["operation_id"]

            # Two workers race to execute the admitted operation at the same time.
            guarded, submit_requests = _playwright_local_guard(
                sync_playwright, self.origin, blocked_urls,
            )
            barrier = threading.Barrier(2)

            def worker_run(_):
                barrier.wait(timeout=10)
                return execute_operation(
                    operation_id,
                    fixture_browser_session=self._session(operation_id, app_id),
                )

            with patch("services.applications.mock_adapter.sync_playwright", side_effect=guarded):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    worker_results = list(pool.map(worker_run, range(2)))
                self.assertEqual(self.store.application(app_id)["state"], "REVIEW_REQUIRED")
                self.assertEqual(submit_requests, [])
                self.assertEqual(self._submit_count(), 0)
                apply_mock(self.store, app_id, self.origin, self.root, submit=True,
                           owner_approval=fixture_approvals(self.store, app_id, self.origin, submit=True))

            self.assertEqual(len(submit_requests), 1)
            self.assertEqual(self._submit_count(), 1)
            self.assertEqual([r["error_category"] for r in worker_results if r["status"] == "BLOCKED"],
                             ["REVIEW_REQUIRED"], worker_results)
            self.assertFalse(any(r["status"] == "COMPLETED" for r in worker_results))
            self.assertEqual(self.store.application(app_id)["state"], "CONFIRMED")

            # Restart the app (fresh Store + fresh TestClient) and replay submission.
            self.store.engine.dispose()
            reopened = Store(self.db_url)
            try:
                self.assertEqual(reopened.application(app_id)["state"], "CONFIRMED")
                # Also verify the similar posting at the same employer remained separate.
                self.assertNotEqual(job_a["id"], job_b["id"])
                with reopened.engine.connect() as connection:
                    jobs_count = len(connection.execute(select(m.jobs.c.id).where(
                        m.jobs.c.company_id == job_b["company_id"],
                    )).all())
                self.assertEqual(jobs_count, 2)
                with self.assertRaisesRegex(AttemptConflict, "APPLICATION_ALREADY_CONFIRMED"):
                    queue_mock_run(
                        reopened, "fixture", app_id, submit=True, request_id="post-restart-retry-148",
                    )
                with patch(
                    "services.applications.mock_adapter.sync_playwright",
                    side_effect=AssertionError("Confirmed replay must not start browser"),
                ):
                    replayed = apply_mock(reopened, app_id, self.origin, self.root, submit=True)
                self.assertEqual(replayed["state"], "CONFIRMED")
                self.assertEqual(self._submit_count(), 1)
                receipt = httpx.get(
                    f"{self.origin}/ats/receipts/{app_id}", timeout=5, trust_env=False,
                ).json()
                self.assertEqual(receipt["submission_count"], 1)
            finally:
                reopened.engine.dispose()

        self.assertEqual(blocked_sockets, [])
        self.assertEqual(blocked_urls, [])

    def test_timeout_after_server_accept_and_restart_never_resend(self):
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        blocked_urls: list[str] = []
        with block_outside_network() as blocked_sockets:
            _, job_b = self._seed_multi_board_job()
            app_id = self._prepare_all_sources_app(job_b, "all-sources-timeout-prep-148")
            request_id = "timeout-after-accept-148"

            def accept_once_then_timeout(route, request):
                response = httpx.post(
                    request.url,
                    content=request.post_data_buffer,
                    headers={"content-type": request.headers["content-type"]},
                    timeout=5,
                    trust_env=False,
                )
                self.assertEqual(response.status_code, 200)
                # Drop response after server accepted to simulate a timeout after acceptance.
                route.abort("timedout")

            guarded, submit_requests = _playwright_local_guard(
                sync_playwright, self.origin, blocked_urls, on_submit=accept_once_then_timeout,
            )

            with (
                patch("services.applications.mock_adapter.sync_playwright", side_effect=guarded),
                patch("services.applications.mock_adapter._receipt", return_value=None),
            ):
                with self.assertRaises(PlaywrightError):
                    apply_mock(
                        self.store, app_id, self.origin, self.root,
                        submit=True, request_id=request_id,
                        owner_approval=fixture_approvals(self.store, app_id, self.origin, submit=True),
                        fixture_browser_session=self._session(request_id, app_id),
                    )

            self.assertEqual(len(submit_requests), 1)
            self.assertEqual(self._submit_count(), 1)
            self.assertEqual(self.store.application(app_id)["state"], "SUBMISSION_UNCONFIRMED")

            # Restart app and verify read-only timeout + eventual read-only confirmation.
            self.store.engine.dispose()
            reopened = Store(self.db_url)
            try:
                with self.assertRaisesRegex(AttemptConflict, "RECONCILIATION_REQUIRED"):
                    queue_mock_run(
                        reopened, "fixture", app_id, submit=True, request_id="blocked-retry-148",
                    )
                with (
                    patch("services.applications.mock_adapter.sync_playwright",
                          side_effect=AssertionError("Must not launch browser while unconfirmed")),
                    patch("services.applications.mock_adapter._receipt", return_value=None),
                ):
                    held = apply_mock(reopened, app_id, self.origin, self.root, submit=True)
                self.assertEqual(held["state"], "SUBMISSION_UNCONFIRMED")
                self.assertEqual(self._submit_count(), 1)

                with TestClient(create_app(
                    reopened, self.origin, self.root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                )) as client:
                    # Receipt lookup times out -> remains held for owner, no resend.
                    with patch.object(MockClient, "get",
                                      side_effect=httpx.ReadTimeout("synthetic receipt timeout")):
                        timeout_check = client.post(
                            f"/profiles/fixture/applications/{app_id}/confirmation-check",
                            json={"request_id": "owner-check-timeout-148"},
                        )
                    self.assertEqual(timeout_check.status_code, 200, timeout_check.text)
                    self.assertEqual(timeout_check.json()["status"], "CHECK_UNAVAILABLE")
                    self.assertEqual(timeout_check.json()["application_state"], "SUBMISSION_UNCONFIRMED")
                    self.assertFalse(timeout_check.json()["submission_attempted"])
                    self.assertEqual(self._submit_count(), 1)

                    # Receipt lookup succeeds -> confirmed via GET only, still exactly 1 POST.
                    with patch("services.applications.mock_adapter.sync_playwright",
                               side_effect=AssertionError("No browser allowed on reconciliation")):
                        recovered = client.post(
                            f"/profiles/fixture/applications/{app_id}/confirmation-check",
                            json={"request_id": "owner-check-recover-148"},
                        )
                    self.assertEqual(recovered.status_code, 200, recovered.text)
                    body = recovered.json()
                    self.assertEqual(body["status"], "CONFIRMED")
                    self.assertEqual(body["application_state"], "CONFIRMED")
                    self.assertEqual(body["provider_method"], "GET")
                    self.assertFalse(body["browser_started"])
                    self.assertFalse(body["submission_attempted"])
                    self.assertEqual(self._submit_count(), 1)
            finally:
                reopened.engine.dispose()

        self.assertEqual(blocked_sockets, [])
        self.assertEqual(blocked_urls, [])

    def test_unclear_outcome_without_receipt_holds_for_owner_and_never_resends(self):
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        blocked_urls: list[str] = []
        with block_outside_network() as blocked_sockets:
            _, job_b = self._seed_multi_board_job()
            app_id = self._prepare_all_sources_app(job_b, "all-sources-unclear-prep-148")
            request_id = "unclear-outcome-148"

            def drop_submit_without_forwarding(route, request):
                # Do not forward to server: server has no receipt and outcome is unknown.
                route.abort("failed")

            guarded, submit_requests = _playwright_local_guard(
                sync_playwright, self.origin, blocked_urls, on_submit=drop_submit_without_forwarding,
            )

            with patch("services.applications.mock_adapter.sync_playwright", side_effect=guarded):
                with self.assertRaises(PlaywrightError):
                    apply_mock(
                        self.store, app_id, self.origin, self.root,
                        submit=True, request_id=request_id,
                        owner_approval=fixture_approvals(self.store, app_id, self.origin, submit=True),
                        fixture_browser_session=self._session(request_id, app_id),
                    )

            self.assertEqual(len(submit_requests), 1)
            self.assertEqual(self._submit_count(), 0)
            self.assertEqual(self.store.application(app_id)["state"], "SUBMISSION_UNCONFIRMED")

            self.store.engine.dispose()
            reopened = Store(self.db_url)
            try:
                with TestClient(create_app(
                    reopened, self.origin, self.root, "redis://127.0.0.1:1/0", operation_mode="FIXTURE",
                )) as client:
                    with patch("services.applications.mock_adapter.sync_playwright",
                               side_effect=AssertionError("No browser allowed on unclear check")):
                        check = client.post(
                            f"/profiles/fixture/applications/{app_id}/confirmation-check",
                            json={"request_id": "owner-unclear-check-148"},
                        )
                    self.assertEqual(check.status_code, 200, check.text)
                    body = check.json()
                    self.assertEqual(body["status"], "NO_VERIFIED_RECEIPT")
                    self.assertEqual(body["application_state"], "SUBMISSION_UNCONFIRMED")
                    self.assertFalse(body["browser_started"])
                    self.assertFalse(body["submission_attempted"])
                    self.assertEqual(body["provider_method"], "GET")

                with self.assertRaisesRegex(AttemptConflict, "RECONCILIATION_REQUIRED"):
                    queue_mock_run(
                        reopened, "fixture", app_id, submit=True, request_id="unclear-resend-148",
                    )
                with patch("services.applications.mock_adapter.sync_playwright",
                           side_effect=AssertionError("No browser allowed on resend attempt")):
                    held = apply_mock(reopened, app_id, self.origin, self.root, submit=True)
                self.assertEqual(held["state"], "SUBMISSION_UNCONFIRMED")
                self.assertEqual(self._submit_count(), 0)
            finally:
                reopened.engine.dispose()

        self.assertEqual(blocked_sockets, [])
        self.assertEqual(blocked_urls, [])


if __name__ == "__main__":
    unittest.main()
