"""Portable negative controls for the #1888 test-only expiry observer."""
from pathlib import Path
import socket
import socketserver
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from redis.exceptions import ConnectionError as RedisConnectionError
from tests.integration import test_rq_ack_redis_reconnect_sustain_009 as reconnect_tests
from tests.integration.test_rq_ack_redis_reconnect_sustain_009 import (
    _RedisDisconnectProxy,
    _admitted_target,
    _await_worker_ready,
    _expiry_observation,
    _natural_expiry_ready,
    _reclaim_diagnosis,
    _reclaim_stage,
    _skip_reason,
    _wait_for_path,
    _wait_for_reclaim,
    _wait_observed,
)


class ExpiryObservationTests(unittest.TestCase):
    def ready(self, **changes):
        return {"started_score": 90.0, "redis_seconds": 92.0, "rq_seconds": 92,
                "execution_pttl": -2, "execution_registry_pttl": -2,
                "maintenance_lock_pttl": -2, **changes}

    def test_all_expiry_clocks_and_lock_must_be_settled(self):
        self.assertTrue(_natural_expiry_ready(self.ready()))
        for change in ({"redis_seconds": 90.9}, {"rq_seconds": 89}, {"execution_pttl": 1},
                       {"execution_registry_pttl": 60000}, {"maintenance_lock_pttl": 5000}):
            with self.subTest(change=change):
                self.assertFalse(_natural_expiry_ready(self.ready(**change)))

    def test_missing_unbounded_or_unexpected_deadlines_refuse(self):
        for change in ({"started_score": None}, {"started_score": float("inf")},
                       {"redis_seconds": float("nan")}, {"started_score": 243.0},
                       {"execution_pttl": -1}, {"execution_registry_pttl": 150001},
                       {"execution_pttl": -3}, {"maintenance_lock_pttl": -1}):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                _natural_expiry_ready(self.ready(**change))

    def test_observer_uses_only_raw_reads_for_exact_captured_execution(self):
        calls = []

        class Pipe:
            def __enter__(self): return self
            def __exit__(self, *args): return None
            def __getattr__(self, name):
                def record(*args):
                    calls.append((name, args))
                    return self
                return record
            def execute(self):
                return [(100, 500000), 90.0, -2, -2, -2, b"started"]

        redis = SimpleNamespace(pipeline=lambda **kw: Pipe())
        job = SimpleNamespace(id="job", origin="queue", key="rq:job:job",
                              started_job_registry=SimpleNamespace(key="rq:wip:queue"),
                              execution_registry=SimpleNamespace(key="rq:executions:job"))
        execution = SimpleNamespace(job_id="job", id="execution", composite_key="job:execution",
                                    key="rq:execution:job:execution")
        with patch("tests.integration.test_rq_ack_redis_reconnect_sustain_009.current_timestamp",
                   return_value=89):
            result = _expiry_observation(redis, job, execution)
        self.assertEqual(result["redis_seconds"], 100.5)
        self.assertEqual(result["rq_seconds"], 89)
        self.assertFalse(_natural_expiry_ready(result))
        self.assertEqual(result["job_status"], "started")
        self.assertEqual(calls, [
            ("time", ()), ("zscore", ("rq:wip:queue", "job:execution")),
            ("pttl", ("rq:execution:job:execution",)), ("pttl", ("rq:executions:job",)),
            ("pttl", ("rq:clean_registries:queue",)), ("hget", ("rq:job:job", "status")),
        ])
        execution.job_id = "different-job"
        with self.assertRaisesRegex(AssertionError, "captured job"):
            _expiry_observation(redis, job, execution)


class ObservedWaitTests(unittest.TestCase):
    def test_reclaim_records_registry_transitions_alongside_operation(self):
        now, trace = [0.0], []
        states = iter([
            dict(state="RUNNING", attempt_count=1, retry_count=0, error=None),
            dict(state="QUEUED", attempt_count=1, retry_count=1, error="LEASE_EXPIRED"),
            dict(state="RUNNING", attempt_count=2, retry_count=1, error=None),
            dict(state="RUNNING", attempt_count=2, retry_count=1, error=None),
            dict(state="COMPLETED", attempt_count=2, retry_count=1, error=None),
        ])
        registry_states = iter([
            {"job_status": "started", "started_registry_contains_job": True,
             "queue_contains_job": False, "execution_count": 1},
            {"job_status": "queued", "started_registry_contains_job": False,
             "queue_contains_job": True, "execution_count": 1},
            {"job_status": "started", "started_registry_contains_job": True,
             "queue_contains_job": False, "execution_count": 2},
            {"job_status": "finished", "started_registry_contains_job": False,
             "queue_contains_job": False, "execution_count": 2},
            {"job_status": "finished", "started_registry_contains_job": False,
             "queue_contains_job": False, "execution_count": 2},
        ])

        def sleep(seconds):
            now[0] += 0.5

        _wait_for_reclaim(
            lambda: next(states), lambda: {"observations": len(trace)}, trace,
            read_registry=lambda: next(registry_states), registry_interval=0.5,
            clock=lambda: now[0], sleep=sleep,
        )
        registry_entries = [entry for entry in trace if entry["phase"] == "registry-transition"]
        self.assertEqual(len(registry_entries), 1)
        self.assertEqual(registry_entries[0]["stage"], "attempt-2-running")
        self.assertEqual(registry_entries[0]["registry"]["job_status"], "finished")
        self.assertEqual(
            [entry["stage"] for entry in trace if entry["phase"] == "reclaim-transition"],
            ["awaiting-lease-recovery", "awaiting-rq-redelivery",
             "attempt-2-running", "completed"],
        )
        self.assertTrue(trace[-1]["satisfied"])

    def test_reclaim_timeout_reports_scheduling_blocker_and_bounded_deadline(self):
        cases = (
            (dict(state="RUNNING", attempt_count=1, retry_count=0, error=None),
             "lease-recovery-scheduling"),
            (dict(state="QUEUED", attempt_count=1, retry_count=1, error="LEASE_EXPIRED"),
             "rq-registry-redelivery"),
            (dict(state="RUNNING", attempt_count=2, retry_count=1, error=None),
             "second-attempt-execution"),
            (dict(state="COMPLETED", attempt_count=2, retry_count=0, error=None),
             "durable-fields-mismatch"),
        )
        for operation, blocker in cases:
            with self.subTest(blocker=blocker):
                now, trace = [0.0], []

                def sleep(seconds):
                    now[0] += 90

                with self.assertRaisesRegex(
                        AssertionError, rf'exceeded 90s.*"blocker": "{blocker}"'):
                    _wait_for_reclaim(
                        lambda: dict(operation),
                        lambda: {"operation": operation, "jitter": now[0]}, trace,
                        read_registry=lambda: {"job_status": "started"},
                        clock=lambda: now[0], sleep=sleep,
                    )
                self.assertEqual(now[0], 90)
                self.assertTrue(trace[-1]["deadline_exhausted"])
                self.assertEqual(trace[-1]["elapsed_seconds"], 90)

    def test_reclaim_stage_requires_exact_durable_completion_fields(self):
        complete = dict(state="COMPLETED", attempt_count=2, retry_count=1, error=None)
        self.assertEqual(_reclaim_stage(complete), "completed")
        self.assertEqual(_reclaim_diagnosis(complete)["blocker"], None)
        for change in ({"attempt_count": 1}, {"retry_count": 0}, {"error": "LEASE_EXPIRED"}):
            with self.subTest(change=change):
                self.assertNotEqual(_reclaim_stage({**complete, **change}), "completed")

    def test_reclaim_records_fast_transitions_and_accepts_markerless_redispatch(self):
        now, trace = [0.0], []
        states = iter([("RUNNING", 1, 0), ("QUEUED", 1, 1), ("RUNNING", 2, 1),
                       ("COMPLETED", 2, 1)])

        def read_operation():
            state, attempt, retry = next(states)
            return dict(state=state, attempt_count=attempt, retry_count=retry, error=None)

        def sleep(seconds):
            now[0] += seconds

        _wait_for_reclaim(read_operation, lambda: {"markers": {}, "started_score": None},
                          trace, clock=lambda: now[0], sleep=sleep)
        self.assertEqual([entry["operation"]["state"] for entry in trace if "operation" in entry],
                         ["RUNNING", "QUEUED", "RUNNING", "COMPLETED"])
        self.assertTrue(trace[-1]["satisfied"])

    def test_reclaim_jitter_and_false_success_signals_do_not_extend_90_seconds(self):
        now, trace = [0.0], []

        def read_operation():
            return dict(state="COMPLETED", attempt_count=1 if now[0] < 30 else 2,
                        retry_count=0 if 30 <= now[0] < 60 else 1,
                        error=None if now[0] < 60 else "STALE")

        def sleep(seconds):
            now[0] += seconds + 0.75

        with self.assertRaisesRegex(AssertionError, 'exceeded 90s.*"started_score": 90'):
            _wait_for_reclaim(read_operation, lambda: {"started_score": 90, "job_status": "finished",
                                                      "markers": {".attempt-2-result": True}},
                              trace, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(now[0], 90)
        self.assertTrue(trace[-1]["deadline_exhausted"])

    def test_progress_does_not_reset_deadline_and_failure_has_observed_state(self):
        now, trace = [0.0], []
        def sleep(seconds): now[0] += seconds
        with self.assertRaisesRegex(AssertionError, 'reclaim exceeded 6s.*"attempt_count": 1'):
            _wait_observed(lambda: False, lambda: {"attempt_count": 1, "changing": now[0]},
                           "reclaim", trace, seconds=6, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(now[0], 6)
        self.assertTrue(trace[-1]["deadline_exhausted"])
        self.assertEqual(len(trace), 3)

    def test_observed_completion_returns_original_result(self):
        now, trace = [0.0], []
        def sleep(seconds): now[0] += seconds
        result = {"status": "COMPLETED"}
        actual = _wait_observed(lambda: result if now[0] >= 1 else None,
                                lambda: {"attempt_count": 2}, "result", trace,
                                seconds=2, clock=lambda: now[0], sleep=sleep)
        self.assertIs(actual, result)
        self.assertTrue(trace[-1]["satisfied"])

    def test_predicate_returning_after_deadline_does_not_pass(self):
        now, trace = [0.0], []
        def late_result():
            now[0] = 3
            return True
        with self.assertRaisesRegex(AssertionError, "result exceeded 2s"):
            _wait_observed(late_result, lambda: {"late": True}, "result", trace,
                           seconds=2, clock=lambda: now[0], sleep=lambda seconds: None)
        self.assertFalse(trace[0]["satisfied"])


class BarrierWaitTests(unittest.TestCase):
    def test_barrier_timeout_is_bounded_and_names_the_missing_barrier(self):
        now = [0.0]
        missing = Path(__file__).resolve().parent / "__synthetic_missing_barrier__"
        self.assertFalse(missing.exists())

        def sleep(seconds):
            now[0] += 15

        with self.assertRaisesRegex(TimeoutError, "synthetic_missing_barrier.*within 30s"):
            _wait_for_path(str(missing), 30, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(now[0], 30)

    def test_existing_barrier_returns_without_sleeping(self):
        _wait_for_path(__file__, clock=lambda: self.fail("existing barrier must return immediately"),
                       sleep=lambda seconds: self.fail("existing barrier must not sleep"))


class DisconnectProxyTests(unittest.TestCase):
    class _EchoHandler(socketserver.BaseRequestHandler):
        def handle(self):
            while True:
                data = self.request.recv(65536)
                if not data:
                    return
                self.request.sendall(data)

    class _EchoServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
        block_on_close = False

    def setUp(self):
        self.backend = self._EchoServer(("127.0.0.1", 0), self._EchoHandler)
        self.backend_thread = threading.Thread(target=self.backend.serve_forever, daemon=True)
        self.backend_thread.start()
        self.addCleanup(self._stop_backend)
        self.proxy = _RedisDisconnectProxy("127.0.0.1", self.backend.server_address[1], 1)
        self.addCleanup(self.proxy.close)

    def _stop_backend(self):
        self.backend.shutdown()
        self.backend.server_close()
        self.backend_thread.join(timeout=3)

    def _connect(self):
        client = socket.create_connection(
            ("127.0.0.1", self.proxy.server.server_address[1]), timeout=3,
        )
        self.addCleanup(client.close)
        client.settimeout(3)
        return client

    @staticmethod
    def _round_trip(client, payload):
        client.sendall(payload)
        received = b""
        while len(received) < len(payload):
            chunk = client.recv(len(payload) - len(received))
            if not chunk:
                break
            received += chunk
        return received

    def test_disconnect_drops_owned_pairs_and_reconnect_accepts_new_connections(self):
        client = self._connect()
        self.assertEqual(self._round_trip(client, b"ping"), b"ping")
        self.proxy.disconnect()
        try:
            self.assertEqual(client.recv(16), b"")
        except (ConnectionError, OSError):
            pass  # A closed socket or EOF both prove the owned pair was dropped.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.proxy.lock:
                if not self.proxy.pairs:
                    break
            time.sleep(0.01)
        with self.proxy.lock:
            self.assertEqual(self.proxy.pairs, set())

        blocked = self._connect()
        try:
            blocked.sendall(b"while-disabled")
            self.assertEqual(blocked.recv(32), b"")
        except (ConnectionError, OSError):
            pass  # The disabled relay may reset before the EOF.

        self.proxy.reconnect()
        reconnected = self._connect()
        self.assertEqual(self._round_trip(reconnected, b"after-reconnect"), b"after-reconnect")


class SkipGuardTests(unittest.TestCase):
    def test_admission_accepts_dynamic_loopback_ports_and_returns_exact_target(self):
        cases = (
            ("redis://127.0.0.1:6379/1", ("127.0.0.1", 6379, 1)),
            ("redis://127.0.0.1:56379/14", ("127.0.0.1", 56379, 14)),
            ("redis://localhost:56379/2", ("localhost", 56379, 2)),
            ("redis://127.0.0.1/8", ("127.0.0.1", 6379, 8)),
            ("redis://[::1]:56380/9", ("::1", 56380, 9)),
        )
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(_admitted_target(url), expected)

    def test_admission_rejects_non_loopback_zero_db_credentials_and_invalid_ports(self):
        for unsafe in (
                None, "", "redis://example.com:6379/1", "redis://192.0.2.8:6379/1",
                "redis://127.0.0.1:6379/0", "redis://127.0.0.1:6379/",
                "redis://127.0.0.1:6379/abc", "http://127.0.0.1:6379/1",
                "rediss://127.0.0.1:6379/1", "redis://user@127.0.0.1:6379/1",
                "redis://:secret@127.0.0.1:6379/1", "redis://127.0.0.1:6379/1?ssl=true",
                "redis://127.0.0.1:6379/1#fragment", "redis://127.0.0.1:bad/1",
                "redis://127.0.0.1:/1", "redis://127.0.0.1:0/1",
                "redis://127.0.0.1:65536/1", "redis://127.0.0.1:6379/1/extra"):
            with self.subTest(url=unsafe):
                self.assertIsNone(_admitted_target(unsafe))

    def test_platform_and_opt_in_skip_reasons_are_exact(self):
        self.assertEqual(
            _skip_reason("redis://127.0.0.1:56379/14", platform="win32"),
            "Requires Linux process identity and pidfd support",
        )
        self.assertEqual(
            _skip_reason("redis://127.0.0.1:56379/0", platform="linux"),
            "Set MJOBS_T11_REDIS_URL to disposable loopback Redis DB 1+",
        )
        self.assertIsNone(_skip_reason("redis://127.0.0.1:56379/14", platform="linux"))
        self.assertIsNone(_skip_reason("redis://127.0.0.1:6379/1", platform="linux"))

    def test_admitted_unreachable_redis_fails_setup_instead_of_skipping(self):
        class FakeRedis:
            def __init__(self):
                self.closed = False

            def ping(self):
                raise RedisConnectionError("synthetic unavailable fixture")

            def close(self):
                self.closed = True

        fake = FakeRedis()
        calls = []

        def from_url(*args, **kwargs):
            calls.append((args, kwargs))
            return fake

        case = reconnect_tests.RqAckRedisReconnectRecoveryTests(
            "test_terminal_commit_before_rq_ack_is_idempotent_after_natural_retry",
        )
        with patch.object(reconnect_tests, "REDIS_URL", "redis://127.0.0.1:56379/14"), \
                patch.object(reconnect_tests, "Redis", SimpleNamespace(from_url=from_url)):
            with self.assertRaises(RedisConnectionError):
                case.setUp()
        self.assertEqual(calls, [
            (("redis://127.0.0.1:56379/14",),
             {"socket_connect_timeout": 2, "socket_timeout": 2}),
        ])
        case.doCleanups()
        self.assertTrue(fake.closed)


class WorkerStartupAdmissionTests(unittest.TestCase):
    def fake_worker(self, states):
        class Registered:
            def __init__(self, state):
                self.state = state

            def get_state(self):
                return self.state

        queue = iter([None if state is None else Registered(state) for state in states])

        class FakeWorker:
            def __init__(self):
                self.calls = 0

            def registered(self):
                self.calls += 1
                return next(queue)

        return FakeWorker()

    def test_waits_for_registration_then_startup_maintenance_idle(self):
        worker = self.fake_worker([None, "started", "idle"])
        now, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        result = _await_worker_ready(worker, seconds=5, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(result.get_state(), "idle")
        self.assertEqual(worker.calls, 3)
        self.assertEqual(sleeps, [0.05, 0.05])

    def test_busy_worker_past_startup_maintenance_is_admitted(self):
        # RQ sets idle and immediately dequeues an already queued job before
        # marking the worker busy, so a poll may never sample the transient
        # idle state even though startup maintenance has already completed.
        worker = self.fake_worker([None, "started"] + ["busy"] * 200)
        now, sleeps = [0.0], []

        def sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        result = _await_worker_ready(worker, seconds=5, clock=lambda: now[0], sleep=sleep)
        self.assertEqual(result.get_state(), "busy")
        self.assertEqual(worker.calls, 3)
        self.assertEqual(sleeps, [0.05, 0.05])

    def test_startup_maintenance_delay_has_its_own_named_timeout(self):
        worker = self.fake_worker(["started"] * 100)
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        with self.assertRaisesRegex(
                AssertionError,
                "production RQ worker did not finish startup maintenance within 1s"):
            _await_worker_ready(worker, seconds=1, clock=lambda: now[0], sleep=sleep)
        self.assertGreaterEqual(now[0], 1)

    def test_registration_delay_has_its_own_named_timeout(self):
        worker = self.fake_worker([None] * 100)
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        with self.assertRaisesRegex(
                AssertionError, "production RQ worker did not register within 1s"):
            _await_worker_ready(worker, seconds=1, clock=lambda: now[0], sleep=sleep)
        self.assertGreaterEqual(now[0], 1)

    def test_worker_exit_during_admission_is_not_delayed_until_timeout(self):
        class ExitedWorker:
            def registered(self):
                raise AssertionError("Owned production worker exited during startup")

        with self.assertRaisesRegex(AssertionError, "exited during startup"):
            _await_worker_ready(
                ExitedWorker(), seconds=90,
                clock=lambda: 0.0,
                sleep=lambda seconds: self.fail("exited worker must not sleep"),
            )
