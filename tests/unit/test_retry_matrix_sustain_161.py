"""MJ-REQ-160: offline queue outage/reopen/reconnect regression evidence.

Real SQLite outbox, dispatcher and worker lifecycle; synthetic Redis/RQ and
collector boundaries only. This does not certify real Redis, concurrent workers,
browser/AI retries or exactly-once external submissions. Requirement is PARTIAL.
"""
from importlib import import_module
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from redis.exceptions import ConnectionError as RedisConnectionError
from rq.exceptions import NoSuchJobError
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from services.discovery.sources.collect import configure_source
from workers.dispatch import dispatch_pending, enqueue_operation
from workers.tasks import execute_operation


from datetime import datetime, timedelta, timezone
import httpx
from services.company_discovery.public_client import HTTPStatusError, PublicFetchError
from services.discovery.sources.errors import SourceError
from workers.operations import MAX_ATTEMPTS, QUEUES
from workers.retries import discovery_retry_plan


from sqlalchemy import update
from workers.dispatch import _pending_operations
from workers.operations import claim
STAMP = "2026-10-24T00:00:00+00:00"
BLOCKERS = ("CAPTCHA_REQUIRED", "AUTH_REQUIRED", "JOB_CLOSED",
            "UNKNOWN_MANDATORY_QUESTION", "SUBMISSION_UNCONFIRMED")

class QueueReconnectTests(unittest.TestCase):
    def test_outage_reopen_reconnect_and_duplicate_delivery_keep_one_execution(self):
        for failure_point in ("ping", "before_enqueue", "after_enqueue"):
            with self.subTest(failure_point=failure_point), tempfile.TemporaryDirectory() as directory:
                self.exercise_outage(Path(directory), failure_point)

    def exercise_outage(self, root, failure_point):
        url = f"sqlite:///{(root / 'retry.db').as_posix()}"
        store = Store(url)
        store.migrate()
        store.bind_workspace_mode("FIXTURE")
        store.save_profile({"id": "fixture", "name": "Retry Fixture",
                            "email": "retry@example.test", "answers": [], "facts": []})
        source = configure_source(store, "offline-reconnect")
        params = {"source_id": source}
        identifier = enqueue_operation(store, "DISCOVER", "fixture", params)
        self.assertEqual(enqueue_operation(store, "DISCOVER", "fixture", params), identifier)
        jobs, deliveries = {}, []
        connected = False
        redis = Mock()

        def ping():
            if not connected and failure_point == "ping":
                raise RedisConnectionError("synthetic outage")
            return True

        def fetch(job_id, *, connection):
            self.assertIs(connection, redis)
            if job_id not in jobs:
                raise NoSuchJobError(job_id)
            return jobs[job_id]

        test = self

        class SyntheticQueue:
            def __init__(self, name, connection):
                test.assertIs(connection, redis)
                self.name = name

            def enqueue(self, function, *args, **options):
                if not connected and failure_point == "before_enqueue":
                    raise RedisConnectionError("synthetic outage")
                job_id = options["job_id"]
                # Deliberately do not deduplicate here: production dispatcher
                # Job.fetch/status protection must prevent a second enqueue.
                deliveries.append((function, args, options.copy()))
                jobs[job_id] = Mock()
                jobs[job_id].get_status.return_value = "queued"
                if not connected and failure_point == "after_enqueue":
                    raise RedisConnectionError("synthetic lost enqueue acknowledgment")

        def row():
            with store.engine.connect() as connection:
                rows = list(connection.execute(select(m.operations)).mappings())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], identifier)
            self.assertEqual(rows[0]["kind"], "DISCOVER")
            self.assertEqual(rows[0]["entity_id"], "fixture")
            self.assertEqual(rows[0]["params"], params)
            return dict(rows[0])

        def reopen():
            nonlocal store
            store.engine.dispose()
            store = Store(url)

        redis.ping.side_effect = ping
        environment = {"MJOBS_DATABASE_URL": url, "MJOBS_OPERATION_MODE": "FIXTURE",
                       "MJOBS_OUTPUT_DIR": str(root)}
        try:
            with patch.dict(os.environ, environment), \
                    patch("socket.socket.connect", side_effect=AssertionError("network forbidden")), \
                    patch("socket.socket.connect_ex", side_effect=AssertionError("network forbidden")), \
                    patch("workers.dispatch.Redis.from_url", return_value=redis), \
                    patch("workers.dispatch.Job.fetch", side_effect=fetch), \
                    patch("workers.dispatch.Queue", SyntheticQueue), \
                    patch("workers.tasks.collect_source", return_value={"jobs_seen": 0}) as collector:
                initial = row()
                self.assertEqual(dispatch_pending(store, "redis://synthetic.invalid/0"),
                                 {"status": "QUEUE_UNAVAILABLE", "count": 0})
                redis.close.assert_called_once_with()
                collector.assert_not_called()
                self.assertEqual(row(), initial)
                reopen()
                self.assertEqual(row(), initial)
                self.assertEqual(row()["state"], "QUEUED")
                self.assertEqual(row()["attempt_count"], 0)
                self.assertEqual(row()["retry_count"], 0)
                self.assertIsNone(row()["next_attempt_at"])
                self.assertEqual(enqueue_operation(store, "DISCOVER", "fixture", params), identifier)

                connected = True
                expected = 0 if failure_point == "after_enqueue" else 1
                self.assertEqual(dispatch_pending(store, "redis://synthetic.invalid/0"),
                                 {"status": "DISPATCHED", "count": expected})
                self.assertEqual(dispatch_pending(store, "redis://synthetic.invalid/0"),
                                 {"status": "DISPATCHED", "count": 0})
                self.assertEqual(len(deliveries), 1)
                function, args, options = deliveries[0]
                self.assertEqual(function, "workers.tasks.execute_operation")
                self.assertEqual(args, (identifier,))
                self.assertEqual(options["job_id"], identifier)
                self.assertGreater(options["job_timeout"], 0)
                collector.assert_not_called()
                module, name = function.rsplit(".", 1)
                self.assertEqual(getattr(import_module(module), name)(*args)["status"], "COMPLETED")
                collector.assert_called_once()
                self.assertEqual(collector.call_args.args[1:3], (source, "fixture"))
                completed = row()
                self.assertEqual(completed["state"], "COMPLETED")
                self.assertEqual(completed["attempt_count"], 1)
                self.assertEqual(completed["retry_count"], 0)
                self.assertIsNotNone(completed["completed_at"])

                # Simulate loss of queue metadata after completion and a stale
                # duplicate delivery. SQLite state, not the fake queue, fences it.
                jobs.clear()
                reopen()
                self.assertEqual(row(), completed)
                self.assertEqual(execute_operation(identifier)["status"], "ALREADY_CLAIMED_OR_CAPACITY")
                self.assertEqual(dispatch_pending(store, "redis://synthetic.invalid/0"),
                                 {"status": "DISPATCHED", "count": 0})
                collector.assert_called_once()
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(row(), completed)
                self.assertEqual(redis.close.call_count, 4)
                with store.engine.connect() as connection:
                    actions = list(connection.execute(select(m.audit.c.action).where(
                        m.audit.c.entity_id == identifier)).scalars())
                self.assertEqual(actions.count("OPERATION_ATTEMPT_STARTED"), 1)
                self.assertEqual(actions.count("OPERATION_ATTEMPT_FINISHED"), 1)
                self.assertNotIn("OPERATION_RETRY_SCHEDULED", actions)
        finally:
            store.engine.dispose()


class RetryMatrixTests(unittest.TestCase):
    def plan(self, failure, *, attempt=1, kind="DISCOVER", params=None, connection=None):
        return discovery_retry_plan(
            connection if connection is not None else Mock(),
            {"kind": kind, "params": params or {}, "attempt_count": attempt},
            failure, STAMP,
        )

    def test_typed_transients_have_exact_bounded_exponential_deadlines(self):
        cases = [(SourceError(code, retry_seconds=0), code) for code in (
            "SOURCE_TIMEOUT", "SOURCE_NETWORK_ERROR", "SOURCE_TIME_LIMIT",
            "SOURCE_SERVER_ERROR", "SOURCE_RATE_LIMITED", "SOURCE_HTTP_500",
            "SOURCE_HTTP_503", "SOURCE_HTTP_599")]
        cases += [(PublicFetchError(code), code) for code in (
            "DNS_TIMEOUT", "DNS_BUSY", "DNS_FAILED", "FETCH_DEADLINE")]
        cases += [(HTTPStatusError(status), "HTTP_STATUS_ERROR") for status in (500, 503, 599)]
        cases += [(error("private diagnostic"), "NETWORK_ERROR") for error in (
            httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadError)]
        for kind in ("DISCOVER", "COMPANY_DISCOVER"):
            for failure, code in cases:
                for attempt in range(1, MAX_ATTEMPTS + 2):
                    with self.subTest(kind=kind, failure=repr(failure), attempt=attempt):
                        plan = self.plan(failure, kind=kind, attempt=attempt)
                        if attempt >= MAX_ATTEMPTS:
                            self.assertIsNone(plan)
                            continue
                        delay = 60 * 2 ** (attempt - 1)
                        self.assertEqual(plan, {
                            "next_attempt_at": (datetime.fromisoformat(STAMP) +
                                                timedelta(seconds=delay)).isoformat(),
                            "error": code,
                            "recovery_metadata": {"action": "RETRY", "reason_code": code,
                                                  "retryable": True, "retry_after_seconds": delay},
                        })

    def test_terminal_and_message_only_transients_cannot_enter_retry_policy(self):
        failures = [factory(code) for code in BLOCKERS
                    for factory in (SourceError, PublicFetchError, RuntimeError)]
        failures += [HTTPStatusError(status) for status in (200, 301, 400, 401, 403, 404, 429, 499, 600)]
        failures += [SourceError(code) for code in (
            "SOURCE_HTTP_503_SUFFIX", "SOURCE_HTTP_50", "SOURCE_HTTP_600",
            "SOURCE_PAYLOAD_INVALID", "SOURCE_UNAVAILABLE")]
        failures += [RuntimeError("SOURCE_TIMEOUT HTTP 503 DNS_TIMEOUT"),
                     ValueError("temporary browser crash"), TimeoutError("AI timeout")]
        # The same generic remote exception may represent a malformed
        # response or an interrupted exchange; its type alone cannot prove
        # that replay is safe, and free-form messages are not policy inputs.
        failures += [httpx.RemoteProtocolError("malformed response"),
                     httpx.RemoteProtocolError("connection interrupted"),
                     httpx.LocalProtocolError("local protocol configuration failure")]
        for kind in ("DISCOVER", "COMPANY_DISCOVER"):
            for failure in failures:
                with self.subTest(kind=kind, failure=repr(failure)):
                    connection = Mock()
                    self.assertIsNone(self.plan(failure, kind=kind, connection=connection))
                    connection.execute.assert_not_called()

    def test_non_discovery_kinds_and_monitoring_never_acquire_a_second_retry_controller(self):
        for kind in sorted(set(QUEUES) - {"DISCOVER", "COMPANY_DISCOVER"}):
            with self.subTest(kind=kind):
                self.assertIsNone(self.plan(httpx.ReadTimeout("timeout"), kind=kind))
        for kind in ("DISCOVER", "COMPANY_DISCOVER"):
            with self.subTest(monitoring_kind=kind):
                self.assertIsNone(self.plan(SourceError("SOURCE_TIMEOUT"), kind=kind,
                                            params={"monitoring_source_id": "owned-monitor"}))

    def test_retry_hint_types_and_bounds_fail_closed_without_shortening_valid_waits(self):
        for hint in (None, True, False, 1.5, "60", -1, 31536001):
            with self.subTest(invalid_hint=hint):
                self.assertIsNone(self.plan(SourceError("SOURCE_TIMEOUT", retry_seconds=hint)))
        for hint in (0, 59, 60, 121, 86401, 31536000):
            with self.subTest(valid_hint=hint):
                plan = self.plan(SourceError("SOURCE_RATE_LIMITED", retry_seconds=hint), attempt=2)
                delay = max(120, hint)
                self.assertEqual(datetime.fromisoformat(plan["next_attempt_at"]),
                                 datetime.fromisoformat(STAMP) + timedelta(seconds=delay))
                # The UI summary is capped, not the durable provider deadline.
                self.assertEqual(plan["recovery_metadata"]["retry_after_seconds"], min(86400, delay))

    def test_source_policy_uses_latest_deadline_and_rejects_missing_or_disabled_sources(self):
        instant = datetime.fromisoformat(STAMP)
        for provider_delay, backoff, poll in ((600, 900, 1200), (1800, 900, 1200), (600, 1800, 1200)):
            with self.subTest(provider=provider_delay, backoff=backoff, poll=poll):
                connection = Mock()
                connection.execute.return_value.mappings.return_value.one_or_none.return_value = {
                    "enabled": True, "last_attempt": STAMP, "poll_interval": poll,
                    "backoff_until": (instant + timedelta(seconds=backoff)).isoformat(),
                }
                plan = self.plan(SourceError("SOURCE_RATE_LIMITED", retry_seconds=provider_delay),
                                 params={"source_id": "synthetic-source"}, connection=connection)
                delay = max(provider_delay, backoff, poll)
                self.assertEqual(datetime.fromisoformat(plan["next_attempt_at"]),
                                 instant + timedelta(seconds=delay))
                self.assertEqual(plan["recovery_metadata"]["retry_after_seconds"], delay)
                connection.execute.assert_called_once()
        for row in (None, {"enabled": False}):
            with self.subTest(row=row):
                connection = Mock()
                connection.execute.return_value.mappings.return_value.one_or_none.return_value = row
                self.assertIsNone(self.plan(SourceError("SOURCE_TIMEOUT"),
                                            params={"source_id": "synthetic-source"}, connection=connection))
                connection.execute.assert_called_once()


class DurableRetryMatrixTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-retry-matrix-")
        self.addCleanup(self.directory.cleanup)
        self.url = f"sqlite:///{(Path(self.directory.name) / 'retry.db').as_posix()}"
        # Any accidental external I/O is a failing test, even if a worker
        # would otherwise catch the exception. The worker may open only this
        # test-owned SQLite file; no deployment or actual queue is involved.
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "socket.getaddrinfo", "socket.create_connection",
                       "subprocess.Popen"):
            blocked = patch(target, side_effect=AssertionError("external I/O forbidden"))
            guard = blocked.start()
            self.addCleanup(blocked.stop)
            self.addCleanup(guard.assert_not_called)

        def fixture_store(url):
            self.assertEqual(url, self.url)
            return Store(url)

        worker_store = patch("workers.tasks.Store", side_effect=fixture_store)
        worker_store.start()
        self.addCleanup(worker_store.stop)
        self.store = Store(self.url)
        self.addCleanup(lambda: self.store.engine.dispose())
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.store.save_profile({"id": "retry-fixture", "name": "Synthetic Retry",
                                 "email": "retry@example.test", "answers": [], "facts": []})
        self.source = configure_source(self.store, "retry-matrix-synthetic")
        self.environment = patch.dict(os.environ, {
            "MJOBS_DATABASE_URL": self.url, "MJOBS_OPERATION_MODE": "FIXTURE",
            "MJOBS_OUTPUT_DIR": self.directory.name,
            "MJOBS_MOCK_ORIGIN": "http://127.0.0.1:8090",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def row(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier)).mappings().one())

    def reopen(self):
        self.store.engine.dispose()
        self.store = Store(self.url)

    def test_transient_then_terminal_blocker_clears_durable_retry_after_reopen(self):
        for code in BLOCKERS:
            with self.subTest(code=code):
                identifier = enqueue_operation(self.store, "DISCOVER", "retry-fixture",
                                               {"source_id": self.source, "case": code})
                with patch("workers.tasks.collect_source", side_effect=httpx.ReadTimeout("private detail")) as provider:
                    self.assertEqual(execute_operation(identifier)["status"], "QUEUED")
                    provider.assert_called_once()
                waiting = self.row(identifier)
                self.assertEqual((waiting["attempt_count"], waiting["retry_count"]), (1, 1))
                self.assertIsNotNone(waiting["next_attempt_at"])
                self.reopen()
                self.assertEqual(self.row(identifier)["next_attempt_at"], waiting["next_attempt_at"])
                self.assertIsNone(claim(self.store, identifier))
                with self.store.engine.connect() as connection:
                    self.assertNotIn(identifier, [row["id"] for row in _pending_operations(connection)])
                # Advance only this synthetic fixture's clock gate, never production state.
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.operations).where(m.operations.c.id == identifier).values(
                        next_attempt_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()))
                with self.store.engine.connect() as connection:
                    self.assertIn(identifier, [row["id"] for row in _pending_operations(connection)])
                with patch("workers.tasks.collect_source", side_effect=SourceError(code)) as provider:
                    self.assertIn(execute_operation(identifier)["status"], {"BLOCKED", "DEAD_LETTERED"})
                    provider.assert_called_once()
                self.reopen()
                stopped = self.row(identifier)
                self.assertEqual((stopped["attempt_count"], stopped["retry_count"]), (2, 1))
                self.assertEqual(stopped["error"], code)
                self.assertIsNone(stopped["next_attempt_at"])
                self.assertIsNotNone(stopped["completed_at"])
                self.assertEqual(stopped["recovery_metadata"]["action"], "MANUAL_REVIEW")
                with self.store.engine.connect() as connection:
                    self.assertNotIn(identifier, [row["id"] for row in _pending_operations(connection)])
                with patch("workers.tasks.collect_source") as provider:
                    execute_operation(identifier)
                    provider.assert_not_called()
                self.assertEqual(self.row(identifier)["attempt_count"], 2)

    def test_source_policy_uses_latest_deadline_and_rejects_missing_or_disabled_sources(self):
        instant = datetime.fromisoformat(STAMP)
        for provider_delay, backoff, poll in ((600, 900, 1200), (1800, 900, 1200), (600, 1800, 1200)):
            with self.subTest(provider=provider_delay, backoff=backoff, poll=poll):
                with self.store.engine.begin() as connection:
                    connection.execute(update(m.job_sources).where(m.job_sources.c.id == self.source).values(
                        last_attempt=STAMP, poll_interval=poll,
                        backoff_until=(instant + timedelta(seconds=backoff)).isoformat()))
                    plan = discovery_retry_plan(connection, {
                        "kind": "DISCOVER", "params": {"source_id": self.source}, "attempt_count": 1,
                    }, SourceError("SOURCE_RATE_LIMITED", retry_seconds=provider_delay), STAMP)
                self.assertEqual(datetime.fromisoformat(plan["next_attempt_at"]),
                                 instant + timedelta(seconds=max(provider_delay, backoff, poll)))
        with self.store.engine.begin() as connection:
            connection.execute(update(m.job_sources).where(m.job_sources.c.id == self.source).values(enabled=False))
        self.reopen()
        for source_id in (self.source, "missing-source"):
            with self.subTest(source=source_id), self.store.engine.connect() as connection:
                self.assertIsNone(discovery_retry_plan(connection, {
                    "kind": "DISCOVER", "params": {"source_id": source_id}, "attempt_count": 1,
                }, SourceError("SOURCE_TIMEOUT"), STAMP))
