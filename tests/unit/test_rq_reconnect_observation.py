"""Portable negative controls for the #1888 test-only expiry observer."""
from types import SimpleNamespace
import unittest

from tests.integration.test_rq_ack_redis_reconnect_sustain_009 import (
    _expiry_observation,
    _natural_expiry_ready,
    _wait_observed,
)


class ExpiryObservationTests(unittest.TestCase):
    def ready(self, **changes):
        return {"started_score": 90.0, "redis_seconds": 92.0,
                "execution_pttl": -2, "execution_registry_pttl": -2,
                "maintenance_lock_pttl": -2, **changes}

    def test_all_expiry_clocks_and_lock_must_be_settled(self):
        self.assertTrue(_natural_expiry_ready(self.ready()))
        for change in ({"redis_seconds": 90.9}, {"execution_pttl": 1},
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
        result = _expiry_observation(redis, job, execution)
        self.assertEqual(result["redis_seconds"], 100.5)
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
