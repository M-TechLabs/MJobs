"""Operator health observes pinned RQ registrations without changing Redis state."""
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from rq import Worker

from services.runtime_health import read_worker_health


class RedisReadSpy:
    """Redis protocol fixture: no sockets; record every supported write."""

    def __init__(self):
        self.connection_pool = SimpleNamespace(connection_kwargs={"socket_timeout": 2.0})
        self.members = {b"rq:worker:present", b"rq:worker:expired"}
        self.writes = []
        self.reads = []
        self.worker_hash = {
            b"state": b"idle",
            b"queues": b"mjobs-ai",
            b"last_heartbeat": b"2026-12-06T12:00:00.000000Z",
        }

    def smembers(self, key):
        self.reads.append(("smembers", key))
        return set(self.members)

    def exists(self, key):
        self.reads.append(("exists", key))
        return key in ("rq:worker:present", b"rq:worker:present")

    def hgetall(self, key):
        self.reads.append(("hgetall", key))
        return dict(self.worker_hash) if key in ("rq:worker:present", b"rq:worker:present") else {}

    def srem(self, key, member):
        self.writes.append(("srem", key, member))
        self.members.discard(member.encode() if isinstance(member, str) else member)
        return 1


class EmptyRegistry:
    def get_job_count(self, *, cleanup=True):
        if cleanup:
            raise AssertionError("Observation may not clean job registries")
        return 0

    def get_job_ids(self, start=0, end=-1, desc=False, cleanup=True):
        if cleanup:
            raise AssertionError("Observation may not clean job registries")
        return []


class EmptyQueue:
    count = 0
    started_job_registry = failed_job_registry = finished_job_registry = EmptyRegistry()

    def __init__(self, name, *, connection):
        self.name = name


class WorkerHealthReadOnlyTests(unittest.TestCase):
    def test_real_rq_worker_observation_keeps_stale_registration_and_socket_timeout(self):
        connection = RedisReadSpy()
        before_members = set(connection.members)
        with patch("services.runtime_health._worker_health_dependencies",
                   return_value=(EmptyQueue, Worker, object, 420)):
            result = read_worker_health(
                connection, now=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc))

        with self.subTest("Redis writes"):
            self.assertEqual(connection.writes, [])
            self.assertEqual(connection.members, before_members)
        with self.subTest("bounded endpoint socket timeout"):
            self.assertEqual(connection.connection_pool.connection_kwargs["socket_timeout"], 2.0)
        self.assertEqual(result["workers"], [
            {"name": "expired", "queues": [], "state": "unknown",
             "heartbeat": None, "stale": True},
            {"name": "present", "queues": ["mjobs-ai"], "state": "idle",
             "heartbeat": "2026-12-06T12:00:00+00:00", "stale": False},
        ])
        queues = {row["name"]: row for row in result["queues"]}
        self.assertEqual(queues["mjobs-ai"]["active_workers"], 1)
        self.assertEqual(queues["mjobs-ai"]["stale_workers"], 0)
        self.assertEqual(queues["mjobs-ai"]["queue_depth"], 0)


if __name__ == "__main__":
    unittest.main()
