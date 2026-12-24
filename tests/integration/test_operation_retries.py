"""Transient worker failures survive restart and respect durable retry deadlines."""
import http.client
import os
import ssl
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import select, update

from packages.persistence import models as m
from packages.persistence.store import Store
from services.company_discovery.flywheel import discover_company_source
from services.company_discovery.public_client import (
    PublicCompanyClient,
    PublicFetchError,
)
from services.discovery.sources.collect import collect_source, configure_source
from services.discovery.sources.greenhouse import SourceError
from services.operations.progress import get_operation_progress
from tests.integration.test_spine import PROFILE
from tests.unit.test_public_company_retry_classification import public_transport_failure
from workers.dispatch import _pending_operations, enqueue_operation
from workers.operations import claim, request_cancel
from workers.tasks import execute_operation


class OperationRetryTests(unittest.TestCase):
    def test_public_transport_failure_survives_restart_and_completes(self):
        for load_robots in (False, True):
            with self.subTest(initial_robots=load_robots):
                candidate = {"company_name": "Synthetic Retry", "company_website": "https://example.test"}
                identifier = enqueue_operation(self.store, "COMPANY_DISCOVER", "transport-candidate-" + str(load_robots), {
                    "candidate": candidate, "profile_id": "fixture"})
                before = datetime.now(UTC)
                def fail(*args, candidate=candidate, load_robots=load_robots, **kwargs):
                    raise public_transport_failure(ConnectionResetError("private transport diagnostic"), load_robots=load_robots,
                        fetch=lambda client: discover_company_source(args[0], candidate, client, **kwargs))
                with patch("workers.tasks.discover_company_source", side_effect=fail):
                    self.assertEqual(execute_operation(identifier)["status"], "QUEUED")
                row = self.row(identifier)
                self.assertEqual((row["error"], row["retry_count"], row["attempt_count"]),
                                 ("TRANSPORT_TRANSIENT", 1, 1))
                self.assertGreaterEqual(datetime.fromisoformat(row["next_attempt_at"]), before + timedelta(seconds=60))
                self.assertNotIn("private transport diagnostic", str(row))
                self.assertIsNone(claim(self.store, identifier))
                with self.store.engine.connect() as connection:
                    self.assertEqual(_pending_operations(connection), [])
                self.store.engine.dispose()
                self.store = Store(self.url)
                self.assertEqual(self.row(identifier)["next_attempt_at"], row["next_attempt_at"])
                self.assertIsNone(claim(self.store, identifier))
                self.make_due(identifier)
                retry_requests = []
                def complete(_store, _candidate, _client, retry_requests=retry_requests, **_kwargs):
                    fresh = PublicCompanyClient("https://example.test")
                    self.assertFalse(fresh._robots_loaded)
                    def request(url, _deadline):
                        retry_requests.append(url)
                        body = "User-agent: *\nAllow: /jobs\nDisallow: /" if url.endswith("/robots.txt") else "synthetic page"
                        return httpx.Response(200, text=body, request=httpx.Request("GET", url))
                    try:
                        with patch.object(fresh, "_request_once", side_effect=request):
                            self.assertEqual(fresh.get("https://example.test/jobs").text, "synthetic page")
                    finally:
                        fresh.close()
                    return {"provider": "none"}
                with patch("workers.tasks.discover_company_source", side_effect=complete):
                    self.assertEqual(execute_operation(identifier)["status"], "COMPLETED")
                self.assertEqual(retry_requests, ["https://example.test/robots.txt", "https://example.test/jobs"])
                self.assertEqual(self.row(identifier)["attempt_count"], 2)
                self.assertIsNone(self.row(identifier)["next_attempt_at"])

    def test_public_transport_retry_stops_if_fresh_robots_policy_denies(self):
        identifier = enqueue_operation(self.store, "COMPANY_DISCOVER", "retry-robots-denied", {
            "candidate": {"company_website": "https://example.test"}, "profile_id": "fixture"})
        failure = public_transport_failure(ConnectionResetError(), load_robots=True)
        with patch("workers.tasks.discover_company_source", side_effect=failure):
            self.assertEqual(execute_operation(identifier)["status"], "QUEUED")
        self.assertIsNone(claim(self.store, identifier))
        self.make_due(identifier)
        requests = []
        def denied(_store, _candidate, _client, **_kwargs):
            fresh = PublicCompanyClient("https://example.test")
            def request(url, _deadline):
                requests.append(url)
                return httpx.Response(403, request=httpx.Request("GET", url))
            try:
                with patch.object(fresh, "_request_once", side_effect=request):
                    fresh.get("https://example.test/jobs")
            finally:
                fresh.close()
        with patch("workers.tasks.discover_company_source", side_effect=denied):
            self.assertEqual(execute_operation(identifier)["status"], "BLOCKED")
        row = self.row(identifier)
        self.assertEqual((row["error"], row["retry_count"], row["attempt_count"]), ("ROBOTS_DENIED", 1, 2))
        self.assertIsNone(row["next_attempt_at"])
        self.assertIsNone(claim(self.store, identifier))
        self.assertEqual(requests, ["https://example.test/robots.txt"])

    def test_public_permanent_and_policy_failures_are_terminal(self):
        failures = [public_transport_failure(ssl.SSLCertVerificationError(1, "private")),
                    public_transport_failure(ssl.SSLError(1, "private")),
                    public_transport_failure(OSError("unknown")),
                    public_transport_failure(ssl.SSLCertVerificationError(1, "timeout"), load_robots=True),
                    public_transport_failure(http.client.RemoteDisconnected(), load_robots=True),
                    PublicFetchError("ROBOTS_DENIED"), PublicFetchError("DNS_PRIVATE")]
        for index, failure in enumerate(failures):
            with self.subTest(index=index):
                identifier = enqueue_operation(self.store, "COMPANY_DISCOVER", f"terminal-{index}", {
                    "candidate": {"company_website": "https://example.test"}, "profile_id": "fixture"})
                with patch("workers.tasks.discover_company_source", side_effect=failure):
                    result = execute_operation(identifier)
                self.assertIn(result["status"], {"BLOCKED", "DEAD_LETTERED"})
                self.assertEqual(self.row(identifier)["retry_count"], 0)
                self.assertIsNone(self.row(identifier)["next_attempt_at"])
                self.assertIsNone(claim(self.store, identifier))

    def database_url(self):
        return f"sqlite:///{(self.root / 'retry.db').as_posix()}"

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.url = self.database_url()
        self.store = Store(self.url)
        if self.url.startswith("sqlite:"):
            self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile(PROFILE)
        self.source = configure_source(self.store, "synthetic-retry-" + uuid4().hex)
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url, "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": str(self.root), "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        })
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.store.engine.dispose()
        self.directory.cleanup()

    def enqueue(self):
        return enqueue_operation(self.store, "DISCOVER", "fixture", {"source_id": self.source})

    def row(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(m.operations.c.id == identifier)).mappings().one())

    def make_due(self, identifier):
        with self.store.engine.begin() as connection:
            connection.execute(update(m.operations).where(m.operations.c.id == identifier).values(
                next_attempt_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat()))

    def run_failure(self, identifier, failure):
        # Only the provider boundary is replaced. Real worker claim, error
        # classification, database completion, audit and outbox run normally.
        with patch("workers.tasks.collect_source", side_effect=failure):
            return execute_operation(identifier)

    def test_transient_failure_persists_backoff_and_completes_same_operation_after_restart(self):
        identifier = self.enqueue()
        before = datetime.now(UTC)
        self.run_failure(identifier, httpx.ReadTimeout("private-provider-message"))
        row = self.row(identifier)
        self.assertEqual(row["state"], "QUEUED")
        self.assertEqual(row["retry_count"], 1)
        self.assertEqual(row["attempt_count"], 1)
        self.assertIsNone(row["completed_at"])
        self.assertEqual(get_operation_progress(self.store, identifier)["next_attempt_at"], row["next_attempt_at"])
        self.assertGreaterEqual(datetime.fromisoformat(row["next_attempt_at"]), before + timedelta(seconds=60))
        self.assertNotIn("private-provider-message", str(row))
        self.assertIsNone(claim(self.store, identifier))
        with self.store.engine.connect() as connection:
            self.assertEqual(_pending_operations(connection), [])
        self.store.engine.dispose()
        self.store = Store(self.url)
        self.assertEqual(self.row(identifier)["next_attempt_at"], row["next_attempt_at"])
        self.make_due(identifier)
        with patch("workers.tasks.collect_source", return_value={"jobs_seen": 0}):
            result = execute_operation(identifier)
        self.assertEqual(result["status"], "COMPLETED")
        self.assertEqual(self.row(identifier)["attempt_count"], 2)
        self.assertIsNone(self.row(identifier)["next_attempt_at"])

    def test_real_source_timeout_policy_survives_restart_and_collects_once_on_retry(self):
        self.source = configure_source(self.store, "retry-remotive-" + uuid4().hex, provider="remotive")
        identifier = self.enqueue()
        requests = []
        def provider(request):
            requests.append(request)
            self.assertEqual(request.method, "GET")
            if len(requests) == 1:
                raise httpx.ReadTimeout("private transport detail", request=request)
            return httpx.Response(200, json={"jobs": [], "job-count": 0})
        collector = partial(collect_source, transport=httpx.MockTransport(provider))
        with patch("workers.tasks.collect_source", collector):
            self.assertEqual(execute_operation(identifier)["status"], "QUEUED")
            row = self.row(identifier)
            with self.store.engine.connect() as connection:
                source = connection.execute(select(m.job_sources).where(m.job_sources.c.id == self.source)).mappings().one()
            self.assertGreaterEqual(datetime.fromisoformat(row["next_attempt_at"]),
                datetime.fromisoformat(source["last_attempt"]) + timedelta(seconds=source["poll_interval"]))
            self.assertGreaterEqual(row["next_attempt_at"], source["backoff_until"])
            self.assertEqual(len(requests), 1)
            self.assertIsNone(claim(self.store, identifier))
            self.store.engine.dispose(); self.store = Store(self.url)
            # Advance persisted policy timestamps in this controlled test;
            # ordinary dispatch cannot bypass either deadline.
            past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
            with self.store.engine.begin() as connection:
                connection.execute(update(m.job_sources).where(m.job_sources.c.id == self.source).values(
                    last_attempt=past, backoff_until=past))
            self.make_due(identifier)
            self.assertEqual(execute_operation(identifier)["status"], "COMPLETED")
        self.assertEqual(len(requests), 2)
        self.assertEqual(self.row(identifier)["attempt_count"], 2)
        self.assertEqual(self.store.count("canonical_jobs"), 0)

    def test_retry_limit_and_exponential_delay_are_bounded_without_reopening_terminal_work(self):
        identifier = self.enqueue()
        for attempt, delay in ((1, 60), (2, 120)):
            before = datetime.now(UTC)
            self.run_failure(identifier, SourceError("SOURCE_HTTP_503"))
            row = self.row(identifier)
            self.assertEqual(row["state"], "QUEUED")
            self.assertEqual(row["attempt_count"], attempt)
            self.assertGreaterEqual(datetime.fromisoformat(row["next_attempt_at"]), before + timedelta(seconds=delay))
            self.make_due(identifier)
        self.run_failure(identifier, SourceError("SOURCE_HTTP_503"))
        row = self.row(identifier)
        self.assertEqual(row["state"], "DEAD_LETTERED")
        self.assertEqual(row["attempt_count"], 3)
        self.assertEqual(row["retry_count"], 2)
        self.assertIsNotNone(row["completed_at"])
        self.assertIsNone(claim(self.store, identifier))
        self.assertEqual(enqueue_operation(self.store, "DISCOVER", "fixture", {"source_id": self.source}), identifier)
        self.assertEqual(self.row(identifier)["state"], "DEAD_LETTERED")

    def test_provider_backoff_and_poll_interval_prevent_an_early_retry(self):
        identifier = self.enqueue()
        provider_due = datetime.now(UTC) + timedelta(hours=2)
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == self.source).values(
                backoff_until=provider_due.isoformat(), last_attempt=datetime.now(UTC).isoformat()))
        self.run_failure(identifier, SourceError("SOURCE_RATE_LIMITED", retry_seconds=3600))
        self.assertGreaterEqual(datetime.fromisoformat(self.row(identifier)["next_attempt_at"]), provider_due)
        self.assertIsNone(claim(self.store, identifier))

    def test_cancellation_during_retry_wait_is_terminal(self):
        identifier = self.enqueue()
        self.run_failure(identifier, httpx.ConnectError("private"))
        self.assertEqual(self.row(identifier)["state"], "QUEUED")
        request_cancel(self.store, identifier)
        self.assertIsNone(self.row(identifier)["next_attempt_at"])
        self.assertIsNone(claim(self.store, identifier))
        self.assertEqual(self.row(identifier)["state"], "CANCELLED")

    def test_cancellation_during_provider_failure_cannot_schedule_a_retry(self):
        identifier = self.enqueue()

        def cancelled_provider(*args, **kwargs):
            request_cancel(self.store, identifier)
            raise httpx.ReadTimeout("private")

        with patch("workers.tasks.collect_source", side_effect=cancelled_provider):
            execute_operation(identifier)
        row = self.row(identifier)
        self.assertEqual(row["state"], "CANCELLED")
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["next_attempt_at"])

    def test_deadline_crossed_inside_operation_fence_cannot_schedule_retry(self):
        identifier = self.enqueue()
        persistence_window = {"entered": False}

        def monotonic():
            return 31.0 if persistence_window["entered"] else 0.0

        def enter_persistence_window(*_args, **_kwargs):
            persistence_window["entered"] = True
            return False

        with patch("workers.tasks.time.monotonic", side_effect=monotonic), \
                patch("workers.tasks.timeout", return_value=30), \
                patch("workers.tasks.collect_source",
                      side_effect=SourceError("SOURCE_NETWORK_ERROR", retry_seconds=120)), \
                patch("workers.tasks.company_refresh_saved", side_effect=enter_persistence_window):
            result = execute_operation(identifier)

        row = self.row(identifier)
        self.assertTrue(persistence_window["entered"])
        self.assertEqual(result["status"], "DEAD_LETTERED")
        self.assertEqual((row["state"], row["error"]),
                         ("DEAD_LETTERED", "OPERATION_TIMEOUT"))
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["next_attempt_at"])

    def test_invalid_timeout_configuration_finalizes_claimed_operation(self):
        identifier = self.enqueue()

        with patch("workers.operations.timeout", return_value=180), \
                patch.dict(os.environ, {"MJOBS_OPERATION_TIMEOUT": "not-an-integer"}):
            result = execute_operation(identifier)

        row = self.row(identifier)
        self.assertEqual(result["status"], "DEAD_LETTERED")
        self.assertEqual((row["state"], row["error"]), ("DEAD_LETTERED", "ValueError"))
        self.assertEqual(row["attempt_count"], 1)
        self.assertIsNotNone(row["completed_at"])
        self.assertIsNone(row["lease_expires_at"])

    def test_apply_mock_failure_ignores_concurrent_cancel_for_retry_precedence(self):
        identifier = enqueue_operation(
            self.store, "APPLY_MOCK", "synthetic-application", {"submit": True})

        def fail_after_cancel(*_args, **_kwargs):
            with self.store.engine.begin() as connection:
                connection.execute(update(m.operations).where(
                    m.operations.c.id == identifier).values(cancel_requested=True))
            raise RuntimeError("synthetic post-submission failure")

        with patch("workers.tasks.validate_run_operation"), \
                patch("workers.tasks.validate_resume_binding"), \
                patch("workers.tasks.apply_mock", side_effect=fail_after_cancel):
            result = execute_operation(identifier)

        row = self.row(identifier)
        self.assertEqual(result["status"], "DEAD_LETTERED")
        self.assertEqual((row["state"], row["error"]), ("DEAD_LETTERED", "RuntimeError"))
        self.assertTrue(row["cancel_requested"])
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["next_attempt_at"])

    def test_nontransient_failures_never_schedule_automatic_retry(self):
        for code in ("AUTH_REQUIRED", "CAPTCHA_REQUIRED", "JOB_CLOSED",
                     "UNKNOWN_MANDATORY_QUESTION", "SUBMISSION_UNCONFIRMED", "SOURCE_HTTP_403"):
            with self.subTest(code=code):
                identifier = enqueue_operation(self.store, "DISCOVER", "fixture", {
                    "source_id": self.source, "negative_control": code})
                self.run_failure(identifier, SourceError(code))
                row = self.row(identifier)
                self.assertIn(row["state"], {"BLOCKED", "DEAD_LETTERED"})
                self.assertEqual(row["retry_count"], 0)
                self.assertIsNone(row["next_attempt_at"])


@unittest.skipUnless(os.environ.get("MJOBS_RETRY_POSTGRES_URL"), "Set MJOBS_RETRY_POSTGRES_URL to an isolated disposable PostgreSQL database")
class PostgreSQLOperationRetryTests(OperationRetryTests):
    @classmethod
    def setUpClass(cls):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy.engine import make_url

        url = os.environ["MJOBS_RETRY_POSTGRES_URL"]
        target = make_url(url)
        if target.database != "mjobs_retry_validation" or target.host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Retry acceptance requires isolated loopback database mjobs_retry_validation")
        config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
        with patch.dict(os.environ, {"MJOBS_DATABASE_URL": url}):
            command.upgrade(config, "head")

    def database_url(self):
        return os.environ["MJOBS_RETRY_POSTGRES_URL"]


if __name__ == "__main__":
    unittest.main()
