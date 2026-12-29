"""P0 recovery evidence for RQ ACK loss and Redis reconnect during a lease.

The tests require the dedicated ``MJOBS_T11_REDIS_URL`` opt-in to a disposable
loopback Redis database (DB 1 or higher), Linux process identity support, and
the production ``OwnedWorker`` harness. They never flush Redis or alter RQ / SQL
timestamps: abandoned executions are recovered only by RQ's normal maintenance
after their real execution-registry TTL expires.

Timing assumptions (test-only bounds; production leases and RQ retention stay
unchanged):

* ``OwnedWorker`` starts the production worker with
  ``MJOBS_OPERATION_TIMEOUT=30``, so a claimed operation lease is
  ``workers.operations.timeout() + 30`` = 60 seconds.
* RQ's job monitor runs every 30 seconds; heartbeat/execution TTL is at most
  ``min(job_timeout, 30) + 60`` = 90 seconds, and the per-job execution
  reference registry retains entries for a further 60 seconds (150 seconds
  maximum). Starting a replacement worker only after the raw registry/score
  clocks have expired is bounded by 150 seconds remaining TTL plus a 30 second
  margin (180 seconds).
* Worker registration and startup RQ registry maintenance share a 90 second
  CI-load allowance. The durable reclaim wait starts only after the replacement
  worker has finished startup maintenance and keeps its 90 second hard bound;
  first-attempt startup gets the same 90 second allowance. The post-reclaim
  stale fencing and terminal-status observations get 60 second bounds.
* The stale attempt gate waits up to 600 seconds. The worst-case horse capture
  (60 seconds) + natural expiry (180) + replacement admission/maintenance (90)
  + reclaim (90) = 420 seconds therefore cannot make the original horse expire
  its own barrier before ownership is reclaimed and fenced.
"""
from __future__ import annotations

import importlib
import ipaddress
import json
import math
import os
from pathlib import Path
import select as socket_select
import socket
import socketserver
import sys
import tempfile
import threading
import time
from urllib.parse import urlparse
import unittest
from unittest.mock import patch
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue, Retry
from rq.executions import Execution
from rq.job import Job
from rq.utils import current_timestamp
from rq.registry import (
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ScheduledJobRegistry,
    StartedJobRegistry,
)
from sqlalchemy import select

from packages.persistence import models as m
from packages.persistence.store import Store
from tests.integration.rq_workhorse_fixture import (
    OwnedWorker,
    delete_owned_job,
    running,
    until,
)
from tests.integration.test_spine import PROFILE
from fixtures.mock_server import fixture_server
from workers.dispatch import dispatch_pending, enqueue_operation
from workers.operations import QUEUES
from workers.tasks import execute_operation


REDIS_URL = os.environ.get("MJOBS_T11_REDIS_URL")
TASK_MODULE = "tests.integration.test_rq_ack_redis_reconnect_sustain_009"
NATURAL_EXPIRY_SECONDS = 180
WORKER_ADMISSION_SECONDS = 90
ATTEMPT_START_SECONDS = 90
HORSE_CAPTURE_SECONDS = 60
RECLAIM_SECONDS = 90
STALE_FENCE_SECONDS = 60
TERMINAL_STATUS_SECONDS = 60
STALE_GATE_SECONDS = 600


def _expiry_observation(redis, job, execution) -> dict:
    """Read the captured execution without invoking any registry cleanup API."""
    if execution.job_id != job.id:
        raise AssertionError("Expiry observation is not bound to the captured job")
    with redis.pipeline(transaction=False) as pipe:
        pipe.time()
        pipe.zscore(job.started_job_registry.key, execution.composite_key)
        pipe.pttl(execution.key)
        pipe.pttl(job.execution_registry.key)
        pipe.pttl(f"rq:clean_registries:{job.origin}")
        pipe.hget(job.key, "status")
        server_time, score, execution_ttl, registry_ttl, maintenance_ttl, status = pipe.execute()
    return {
        "job_id": job.id, "execution_id": execution.id,
        "redis_seconds": server_time[0] + server_time[1] / 1_000_000,
        "rq_seconds": current_timestamp(),
        "started_score": score, "execution_pttl": execution_ttl,
        "execution_registry_pttl": registry_ttl, "maintenance_lock_pttl": maintenance_ttl,
        "job_status": status.decode() if isinstance(status, bytes) else status,
    }


def _natural_expiry_ready(observation: dict) -> bool:
    """Require all real expiry clocks, with a fixed bound and no clock edits."""
    score, now = observation["started_score"], observation["redis_seconds"]
    if (score is None or not math.isfinite(score) or not math.isfinite(now)
            or score - now > 150):
        raise AssertionError("Captured execution has no bounded started-registry deadline")
    for key in ("execution_pttl", "execution_registry_pttl"):
        if observation[key] != -2 and not 0 <= observation[key] <= 150_000:
            raise AssertionError(f"Unexpected captured execution TTL: {key}")
    if observation["maintenance_lock_pttl"] < -2 or observation["maintenance_lock_pttl"] == -1:
        raise AssertionError("Unbounded registry maintenance lock")
    # RQ 2.12 StartedJobRegistry.cleanup defaults to the worker's integer UTC
    # timestamp. Redis expiry alone cannot guarantee startup cleanup sees the
    # composite as expired. Both workers and this observer share the same host.
    return (math.floor(now) > score
            and observation["rq_seconds"] > score
            and observation["execution_pttl"] == -2
            and observation["execution_registry_pttl"] == -2
            and observation["maintenance_lock_pttl"] == -2)


def _wait_observed(predicate, observe, phase, trace, *, seconds,
                   clock=time.monotonic, sleep=time.sleep):
    """Bound each phase; retain state transitions without resetting its deadline."""
    started = clock()
    deadline, next_sample = started + seconds, started
    while clock() < deadline:
        result = predicate()
        now = clock()
        on_time = now <= deadline
        if result or now >= next_sample:
            trace.append({"phase": phase, "elapsed_seconds": now - started,
                          "satisfied": bool(result) and on_time, "observation": observe()})
            next_sample = now + 5
        if result and on_time:
            return result
        if not on_time:
            break
        sleep(min(.25, max(0, deadline - clock())))
    observation = observe()
    trace.append({"phase": phase, "elapsed_seconds": clock() - started,
                  "satisfied": False, "deadline_exhausted": True, "observation": observation})
    raise AssertionError(f"{phase} exceeded {seconds}s: {json.dumps(observation, default=str, sort_keys=True)}")


_RECLAIM_BLOCKERS = {
    "completed": None,
    "awaiting-lease-recovery": "lease-recovery-scheduling",
    "awaiting-rq-redelivery": "rq-registry-redelivery",
    "attempt-2-running": "second-attempt-execution",
    "completed-inconsistent-fields": "durable-fields-mismatch",
    "unexpected-state": "unexpected-durable-state",
}


def _reclaim_stage(operation: dict) -> str:
    """Classify durable reclaim progress from the observable operation row."""
    state = operation.get("state")
    attempt = operation.get("attempt_count")
    if (state == "COMPLETED" and attempt == 2 and operation.get("retry_count") == 1
            and operation.get("error") is None):
        return "completed"
    if state == "RUNNING" and isinstance(attempt, int) and attempt <= 1:
        return "awaiting-lease-recovery"
    if state == "QUEUED":
        return "awaiting-rq-redelivery"
    if state == "RUNNING" and attempt == 2:
        return "attempt-2-running"
    if state == "COMPLETED":
        return "completed-inconsistent-fields"
    return "unexpected-state"


def _reclaim_diagnosis(operation: dict, registry: dict | None = None) -> dict:
    """Report the durable stage and scheduling blocker seen at a reclaim sample."""
    stage = _reclaim_stage(operation)
    diagnosis = {
        "stage": stage,
        "blocker": _RECLAIM_BLOCKERS[stage],
        "state": operation.get("state"),
        "attempt_count": operation.get("attempt_count"),
        "retry_count": operation.get("retry_count"),
        "error": operation.get("error"),
    }
    if registry is not None:
        diagnosis["registry"] = registry
    return diagnosis


def _wait_for_reclaim(read_operation, observe, trace, *, read_registry=None,
                      registry_interval=1.0, seconds=RECLAIM_SECONDS,
                      clock=time.monotonic, sleep=time.sleep):
    """Poll durable reclaim progress and raw RQ registry transitions within a bound.

    The outbox may dispatch execute_operation directly without our task wrapper.
    Neither a marker nor an RQ status alone proves durable completion, so the
    completion predicate stays on the operation row while raw job/registry
    membership is sampled alongside it for failure diagnosis.
    """
    started = clock()
    previous_operation = None
    previous_registry = None
    next_registry_at = started
    latest_diagnosis = None

    def completed():
        nonlocal previous_operation, previous_registry, next_registry_at, latest_diagnosis
        operation = read_operation()
        now = clock()
        registry = previous_registry
        if read_registry is not None and now >= next_registry_at:
            registry = read_registry()
            next_registry_at = now + registry_interval
        latest_diagnosis = _reclaim_diagnosis(operation, registry)
        if operation != previous_operation:
            trace.append({"phase": "reclaim-transition", "elapsed_seconds": now - started,
                          "stage": latest_diagnosis["stage"], "operation": operation,
                          "registry": registry, "registry_observed": read_registry is not None})
            previous_operation = operation
        elif registry != previous_registry and registry is not None:
            trace.append({"phase": "registry-transition", "elapsed_seconds": now - started,
                          "stage": latest_diagnosis["stage"], "registry": registry})
        if registry is not None:
            previous_registry = registry
        return latest_diagnosis["stage"] == "completed"

    try:
        _wait_observed(completed, observe, "recovered operation did not complete its second attempt",
                       trace, seconds=seconds, clock=clock, sleep=sleep)
    except AssertionError as error:
        diagnosis = latest_diagnosis or _reclaim_diagnosis({"state": "UNKNOWN"})
        raise AssertionError(
            f"{error} [reclaim={json.dumps(diagnosis, default=str, sort_keys=True)}]",
        ) from None


def _await_worker_ready(worker, *, seconds=WORKER_ADMISSION_SECONDS,
                        clock=time.monotonic, sleep=time.sleep):
    """Bound registration and startup maintenance within one admission window.

    RQ publishes the worker record before its first maintenance loop runs, then
    enters ``idle`` or ``busy`` only after that loop. The idle state is
    transient when a queued job is already waiting: RQ sets ``idle`` and
    immediately dequeues the job, marking the worker ``busy``. Observing either
    state proves startup registry maintenance has completed so its delay is not
    charged to the later reclaim observation.
    """
    started = clock()
    deadline = started + seconds
    registered = False
    while True:
        candidate = worker.registered()
        if candidate is not None:
            registered = True
            if candidate.get_state() in {"idle", "busy"}:
                return candidate
        now = clock()
        if now >= deadline:
            phase = "finish startup maintenance" if registered else "register"
            raise AssertionError(
                f"production RQ worker did not {phase} within {seconds}s",
            )
        sleep(min(.05, max(0, deadline - now)))


def _admitted_target(url: str | None) -> tuple[str, int, int] | None:
    """Accept only explicit loopback Redis with a nonzero numeric DB."""
    if not isinstance(url, str) or not url:
        return None
    try:
        parsed = urlparse(url)
        database = parsed.path.removeprefix("/")
        host = parsed.hostname
        if (parsed.scheme != "redis" or not host or not database.isdigit()
                or int(database) < 1 or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or parsed.netloc.rsplit("@", 1)[-1].endswith(":")):
            return None
        port = 6379 if parsed.port is None else parsed.port
        if not 1 <= port <= 65535:
            return None
        if host.casefold() != "localhost" and not ipaddress.ip_address(host).is_loopback:
            return None
        return host, int(port), int(database)
    except (TypeError, ValueError):
        return None


def _skip_reason(url: str | None, *, platform: str = sys.platform) -> str | None:
    """Keep platform and opt-in skips deterministic and independently verifiable."""
    if platform != "linux":
        return "Requires Linux process identity and pidfd support"
    if _admitted_target(url) is None:
        return "Set MJOBS_T11_REDIS_URL to disposable loopback Redis DB 1+"
    return None


def _write_marker(path: str, value: str = "ready") -> None:
    target = Path(path)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(target)


def _wait_for_path(path: str, seconds: float = STALE_GATE_SECONDS, *,
                   clock=time.monotonic, sleep=time.sleep) -> None:
    target = Path(path)
    if target.exists():
        return
    started = clock()
    deadline = started + seconds
    while not target.exists():
        now = clock()
        if now >= deadline:
            raise TimeoutError(
                f"owned integration barrier {target.name!r} was not released within {seconds}s",
            )
        sleep(min(0.05, max(0, deadline - now)))


def rq_commit_then_wait(operation_id: str, result_path: str, release_path: str) -> dict:
    """Commit the real operation, then hold the RQ horse before ACK."""
    result = execute_operation(operation_id)
    _write_marker(result_path, json.dumps(result, sort_keys=True))
    _wait_for_path(release_path)
    return result


def rq_reconnect_attempt(operation_id: str, marker_prefix: str, release_first: str) -> dict:
    """Pause attempt 1 after effects commit; let a later attempt fence it."""
    task_module = importlib.import_module("workers.tasks")
    store = Store(os.environ["MJOBS_DATABASE_URL"])
    try:
        with store.engine.connect() as connection:
            prior_attempt = connection.execute(select(
                m.operations.c.attempt_count,
            ).where(m.operations.c.id == operation_id)).scalar_one()
    finally:
        store.engine.dispose()
    attempt = prior_attempt + 1
    original_recalculate = task_module.recalculate
    original_timeout = task_module.timeout

    def recalculate_and_gate(*args, **kwargs):
        value = original_recalculate(*args, **kwargs)
        if attempt == 1:
            _write_marker(marker_prefix + ".attempt-1-effects")
            _wait_for_path(release_first)
        else:
            _write_marker(marker_prefix + f".attempt-{attempt}-effects")
        return value

    # The operation lease still uses workers.operations.timeout (30s) plus its
    # 30s recovery margin; only the task's execution deadline is widened to the
    # stale-attempt barrier so attempt 1 can remain alive while the natural
    # lease/registry expirations and recovery occur.
    task_module.recalculate = recalculate_and_gate
    task_module.timeout = lambda: STALE_GATE_SECONDS
    try:
        result = task_module.execute_operation(operation_id)
        _write_marker(marker_prefix + f".attempt-{attempt}-result", json.dumps(result, sort_keys=True))
        return result
    finally:
        task_module.recalculate = original_recalculate
        task_module.timeout = original_timeout


class _RedisDisconnectProxy:
    """A test-owned loopback TCP relay that can drop only its own sockets."""

    class _Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True
        block_on_close = False

    def __init__(self, backend_host: str, backend_port: int, database: int):
        self.backend = (backend_host, backend_port)
        self.database = database
        self.enabled = True
        self.lock = threading.Lock()
        self.pairs: set[tuple[socket.socket, socket.socket]] = set()
        owner = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                client = self.request
                upstream = None
                try:
                    with owner.lock:
                        if not owner.enabled:
                            return
                    upstream = socket.create_connection(owner.backend, timeout=3)
                    pair = (client, upstream)
                    with owner.lock:
                        if not owner.enabled:
                            return
                        owner.pairs.add(pair)
                    while True:
                        readable, _, _ = socket_select.select([client, upstream], [], [], 0.25)
                        if not readable:
                            with owner.lock:
                                if not owner.enabled:
                                    return
                            continue
                        for source in readable:
                            data = source.recv(65536)
                            if not data:
                                return
                            destination = upstream if source is client else client
                            destination.sendall(data)
                except (ConnectionError, OSError, socket.timeout, ValueError):
                    return
                finally:
                    if upstream is not None:
                        with owner.lock:
                            owner.pairs.discard((client, upstream))
                        for endpoint in (client, upstream):
                            try:
                                endpoint.close()
                            except OSError:
                                pass

        self.server = self._Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"redis://127.0.0.1:{self.server.server_address[1]}/{self.database}"

    def disconnect(self) -> None:
        with self.lock:
            self.enabled = False
            pairs = list(self.pairs)
        for pair in pairs:
            for endpoint in pair:
                try:
                    endpoint.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    endpoint.close()
                except OSError:
                    pass

    def reconnect(self) -> None:
        with self.lock:
            self.enabled = True

    def close(self) -> None:
        self.disconnect()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _effect_snapshot(database_url: str, profile_id: str) -> tuple:
    store = Store(database_url)
    try:
        with store.engine.connect() as connection:
            rows = connection.execute(select(
                m.matches.c.job_id,
                m.matches.c.profile_id,
                m.matches.c.profile_version,
                m.matches.c.score,
                m.matches.c.missing,
                m.matches.c.components,
            ).where(m.matches.c.profile_id == profile_id).order_by(
                m.matches.c.job_id,
            )).mappings()
            return tuple(tuple(row[key] for key in (
                "job_id", "profile_id", "profile_version", "score", "missing", "components",
            )) for row in rows)
    finally:
        store.engine.dispose()


def _operation_and_audit(database_url: str, operation_id: str) -> tuple[dict, list[tuple[str, dict]]]:
    store = Store(database_url)
    try:
        with store.engine.connect() as connection:
            operation = dict(connection.execute(select(m.operations).where(
                m.operations.c.id == operation_id,
            )).mappings().one())
            audit = [(row.action, row.payload) for row in connection.execute(select(
                m.audit.c.action, m.audit.c.payload,
            ).where(m.audit.c.entity_id == operation_id).order_by(m.audit.c.timestamp))]
        return operation, audit
    finally:
        store.engine.dispose()


def _assert_registry_state(test: unittest.TestCase, redis, queue: Queue, operation_id: str) -> None:
    registries = (
        StartedJobRegistry(queue=queue),
        FailedJobRegistry(queue=queue),
        ScheduledJobRegistry(queue=queue),
        DeferredJobRegistry(queue=queue),
    )
    for registry in registries:
        test.assertNotIn(operation_id, registry.get_job_ids(cleanup=False), registry.name)
    test.assertNotIn(operation_id, queue.get_job_ids())
    test.assertIn(operation_id, FinishedJobRegistry(queue=queue).get_job_ids(cleanup=False))


_SKIP_REASON = _skip_reason(REDIS_URL)


@unittest.skipIf(_SKIP_REASON is not None, _SKIP_REASON or "")
class RqAckRedisReconnectRecoveryTests(unittest.TestCase):
    def setUp(self):
        admitted = _admitted_target(REDIS_URL)
        if admitted is None:
            self.skipTest("MJOBS_T11_REDIS_URL is not an admitted disposable loopback DB")
        self.redis = Redis.from_url(REDIS_URL, socket_connect_timeout=2, socket_timeout=2)
        self.addCleanup(self.redis.close)
        # An explicitly admitted target is an opt-in, not a best-effort probe:
        # an unreachable fixture must fail rather than turn into a silent skip.
        self.redis.ping()
        self.queue = Queue(QUEUES["DISCOVER"], connection=self.redis)
        registries = (
            StartedJobRegistry(queue=self.queue), FailedJobRegistry(queue=self.queue),
            ScheduledJobRegistry(queue=self.queue), DeferredJobRegistry(queue=self.queue),
        )
        if self.queue.get_job_ids() or any(r.get_job_ids(cleanup=False) for r in registries):
            self.skipTest("dedicated RQ queue/registries are occupied; preserving unrelated jobs")
        self.directory = tempfile.TemporaryDirectory(prefix="mjobs-rq-ack-reconnect-009-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database_url = f"sqlite:///{(self.root / 'operations.db').as_posix()}"
        self.store = Store(self.database_url)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.addCleanup(self.store.engine.dispose)
        self.profile_id = "rq-ack-" + uuid4().hex
        self.profile = {**PROFILE, "id": self.profile_id}
        self.store.save_profile(self.profile)
        with fixture_server() as origin:
            from services.discovery.matching import recalculate
            from services.discovery.pipeline import discover
            discover(self.store, origin, self.profile_id)
            # Discovery stores the legacy scoring components and a rescore writes the current
            # scoring method version. Settle the rows on the current method first so the
            # snapshots below prove that attempts and retries add no further change.
            recalculate(self.store, self.profile_id)
        self.origin = origin
        self.operation_id = enqueue_operation(
            self.store, "DISCOVER", self.profile_id, {"rescore_only": True},
        )
        self.workers: list[OwnedWorker] = []
        self.captured_executions: set[str] = set()
        self.job: Job | None = None

    def _start_worker(self, suffix: str, redis_url: str, *, retain_root_on_exit=False) -> OwnedWorker:
        worker = OwnedWorker(
            self.store, self.redis, redis_url, self.origin, self.root, suffix,
            queue=QUEUES["DISCOVER"], retain_root_on_exit=retain_root_on_exit,
        )
        worker.__enter__()
        self.workers.append(worker)
        _await_worker_ready(worker)
        return worker

    def _enqueue(self, function_name: str, *args) -> Job:
        original_enqueue = Queue.enqueue

        def enqueue_wrapped(queue, function, *job_args, **kwargs):
            if function == "workers.tasks.execute_operation" and job_args == (self.operation_id,):
                options = {**kwargs, "job_timeout": STALE_GATE_SECONDS, "retry": Retry(max=1)}
                return original_enqueue(
                    queue, function_name, self.operation_id, *args, **options,
                )
            return original_enqueue(queue, function, *job_args, **kwargs)

        with patch("workers.dispatch.Queue.enqueue", new=enqueue_wrapped):
            dispatched = dispatch_pending(self.store, REDIS_URL)
        self.assertEqual(dispatched, {"status": "DISPATCHED", "count": 1})
        job = Job.fetch(self.operation_id, connection=self.redis)
        self.job = job
        return job

    def _capture_and_abandon(self, worker: OwnedWorker, job: Job):
        execution = until(
            lambda: worker.capture_horse(job),
            "owned RQ workhorse did not enter the active lease",
            seconds=HORSE_CAPTURE_SECONDS,
        )
        self.captured_executions.add(execution.id)
        worker.abandon()
        until(lambda: not any(running(item) for item in worker.owned.values()),
              "owned worker tree survived its verified interruption", seconds=5)
        return execution

    def tearDown(self):
        for worker in reversed(self.workers):
            if worker.log and not worker.log.closed:
                worker.__exit__()
        if self.job is not None:
            self.captured_executions.update(
                execution.id for execution in self.job.get_executions()
            )
            if self.captured_executions:
                # Wait for RQ's real per-execution retention window. The helper
                # removes only expired references captured from this UUID job.
                until(lambda: all(
                    self.redis.pttl(Execution(identifier, self.job.id, self.redis).key) == -2
                    for identifier in self.captured_executions
                ), "owned RQ execution references did not expire naturally", seconds=150)
                delete_owned_job(self.job, self.captured_executions, self.workers)
            else:
                for worker in self.workers:
                    worker.assert_stopped()
                self.job.delete()

    def test_terminal_commit_before_rq_ack_is_idempotent_after_natural_retry(self):
        before = _effect_snapshot(self.database_url, self.profile_id)
        marker = str(self.root / "terminal-commit.json")
        release = str(self.root / "release-terminal-retry")
        job = self._enqueue(f"{TASK_MODULE}.rq_commit_then_wait", marker, release)
        first_worker = self._start_worker("ack-loss-first", REDIS_URL)
        until(lambda: Path(marker).exists(), "operation did not commit before RQ ACK",
              seconds=ATTEMPT_START_SECONDS)
        operation, audit_before_retry = _operation_and_audit(self.database_url, self.operation_id)
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertEqual(operation["attempt_count"], 1)
        self.assertEqual(json.loads(Path(marker).read_text(encoding="utf-8"))["status"], "COMPLETED")
        self.assertEqual(sum(action == "OPERATION_ATTEMPT_STARTED" for action, _ in audit_before_retry), 1)
        self.assertEqual(sum(action == "OPERATION_ATTEMPT_FINISHED" for action, _ in audit_before_retry), 1)
        self.assertEqual(job.get_status(refresh=True), "started")
        self.assertIn(job.id, StartedJobRegistry(queue=self.queue).get_job_ids(cleanup=False))
        execution = self._capture_and_abandon(first_worker, job)
        Path(release).touch()

        trace = []
        operation_columns = m.operations.c
        expiry_query = select(operation_columns.state, operation_columns.attempt_count,
                              operation_columns.retry_count, operation_columns.error).where(
            operation_columns.id == self.operation_id)

        def observe_expiry():
            state = _expiry_observation(self.redis, job, execution)
            with self.store.engine.connect() as connection:
                operation = dict(connection.execute(expiry_query).mappings().one())
            state["operation"] = operation
            state["reclaim_stage"] = _reclaim_stage(operation)
            state["markers"] = {"terminal-result": Path(marker).exists()}
            return state

        # Wait for RQ's real execution/registry expiry instead of sleeping a
        # computed TTL; a fresh production worker then invokes normal registry
        # maintenance, which retries this same UUID job.
        _wait_observed(
            lambda: _natural_expiry_ready(_expiry_observation(self.redis, job, execution)),
            observe_expiry, "natural-expiry-after-rq-ack-loss", trace,
            seconds=NATURAL_EXPIRY_SECONDS,
        )
        second_worker = self._start_worker("ack-loss-retry", REDIS_URL)
        until(lambda: job.get_status(refresh=True) == "finished",
              "natural RQ maintenance did not redeliver and finish the stable job",
              seconds=RECLAIM_SECONDS)
        second_worker.__exit__()

        reopened, replay_audit = _operation_and_audit(self.database_url, self.operation_id)
        self.assertEqual(reopened["state"], "COMPLETED")
        self.assertEqual(reopened["attempt_count"], 1)
        self.assertEqual(reopened["retry_count"], 0)
        self.assertEqual(_effect_snapshot(self.database_url, self.profile_id), before)
        actions = [action for action, _payload in replay_audit]
        self.assertEqual(actions.count("OPERATION_ATTEMPT_STARTED"), 1)
        self.assertEqual(actions.count("OPERATION_ATTEMPT_FINISHED"), 1)
        self.assertEqual(json.loads(Path(marker).read_text(encoding="utf-8"))["status"],
                         "ALREADY_CLAIMED_OR_CAPACITY")
        _assert_registry_state(self, self.redis, self.queue, self.operation_id)

    def test_proxy_disconnect_natural_expiry_reclaims_and_fences_stale_attempt(self):
        before = _effect_snapshot(self.database_url, self.profile_id)
        marker_prefix = str(self.root / "reconnect")
        release_first = str(self.root / "release-stale-attempt")
        backend_host, backend_port, database = _admitted_target(REDIS_URL)
        proxy = _RedisDisconnectProxy(backend_host, backend_port, database)
        self.addCleanup(proxy.close)
        job = self._enqueue(f"{TASK_MODULE}.rq_reconnect_attempt", marker_prefix, release_first)
        # The production loop may naturally exit on Redis loss. Retain its
        # original PID so the existing ancestry seal can still prove teardown.
        # This does not extend the RQ heartbeat or operation lease.
        first_worker = self._start_worker("redis-disconnect-first", proxy.url,
                                          retain_root_on_exit=True)
        until(lambda: Path(marker_prefix + ".attempt-1-effects").exists(),
              "attempt 1 did not commit its deterministic effect before the Redis outage",
              seconds=ATTEMPT_START_SECONDS)
        operation_before_outage, _audit_before_outage = _operation_and_audit(
            self.database_url, self.operation_id,
        )
        self.assertEqual(operation_before_outage["state"], "RUNNING")
        self.assertEqual(operation_before_outage["attempt_count"], 1)
        self.assertEqual(_effect_snapshot(self.database_url, self.profile_id), before)
        execution = until(
            lambda: first_worker.capture_horse(job),
            "attempt 1 was not running in the owned production workhorse",
            seconds=HORSE_CAPTURE_SECONDS,
        )
        self.captured_executions.add(execution.id)
        trace = []
        started_key = StartedJobRegistry(queue=self.queue).key
        job_key = job.key
        queue_key = self.queue.key
        execution_registry_key = job.execution_registry.key

        def read_rq_registry():
            """Read-only RQ state alongside the durable reclaim row."""
            try:
                with self.redis.pipeline(transaction=False) as pipe:
                    pipe.hget(job_key, "status")
                    pipe.zrange(started_key, 0, -1)
                    pipe.lrange(queue_key, 0, -1)
                    pipe.zcard(execution_registry_key)
                    status, started_members, queued_members, execution_count = pipe.execute()
            except RedisError as error:
                return {"redis_error": type(error).__name__}

            def text(value):
                return value.decode() if isinstance(value, bytes) else value

            started_ids = [text(value) for value in started_members]
            queued_ids = [text(value) for value in queued_members]
            return {
                "job_status": text(status),
                "started_registry_contains_job": any(
                    value == job.id or value.startswith(job.id + ":")
                    for value in started_ids
                ),
                "queue_contains_job": job.id in queued_ids,
                "started_members": len(started_ids),
                "queued_members": len(queued_ids),
                "execution_count": int(execution_count),
            }

        def observe():
            operation, audit = _operation_and_audit(self.database_url, self.operation_id)
            state = _expiry_observation(self.redis, job, execution)
            operation_summary = {key: operation[key] for key in (
                "state", "attempt_count", "retry_count", "lease_expires_at", "next_attempt_at", "error",
            )}
            registry = read_rq_registry()
            state["operation"] = operation_summary
            state["registry"] = registry
            state["reclaim"] = _reclaim_diagnosis(operation_summary, registry)
            state["audit_actions"] = [action for action, _ in audit]
            state["markers"] = {suffix: Path(marker_prefix + suffix).exists() for suffix in (
                ".attempt-1-effects", ".attempt-1-result", ".attempt-2-effects", ".attempt-2-result",
            )}
            state["workers"] = [{
                "name": worker.worker.name if worker.worker is not None else None,
                "state": worker.worker.get_state() if worker.worker is not None else None,
                "process_exit": worker.process.poll(),
                "owned_root_running": running(worker.identity),
                "retained_root_exit": (worker.root_exit_receipt.read_text(encoding="utf-8")
                                       if worker.retain_root_on_exit
                                       and worker.root_exit_receipt.exists() else None),
            } for worker in self.workers]
            with proxy.lock:
                state["proxy"] = {"enabled": proxy.enabled, "connected_pairs": len(proxy.pairs)}
            return state

        def save_evidence():
            logs = {}
            for worker in self.workers:
                if worker.log_path.exists():
                    with worker.log_path.open("rb") as stream:
                        stream.seek(max(0, stream.seek(0, os.SEEK_END) - 8192))
                        logs[worker.log_path.name] = stream.read(8192).decode(errors="replace")
            receipt = {"operation_id": self.operation_id, "job_id": job.id,
                       "captured_execution_id": execution.id, "trace": trace,
                       "worker_log_tails": logs,
                       "timing_bounds": {
                           "natural_expiry_seconds": NATURAL_EXPIRY_SECONDS,
                           "worker_admission_seconds": WORKER_ADMISSION_SECONDS,
                           "attempt_start_seconds": ATTEMPT_START_SECONDS,
                           "horse_capture_seconds": HORSE_CAPTURE_SECONDS,
                           "reclaim_seconds": RECLAIM_SECONDS,
                           "stale_fence_seconds": STALE_FENCE_SECONDS,
                           "terminal_status_seconds": TERMINAL_STATUS_SECONDS,
                           "stale_gate_seconds": STALE_GATE_SECONDS,
                       }}
            output = Path(__file__).resolve().parents[2] / "outputs" / "ci"
            output.mkdir(parents=True, exist_ok=True)
            (output / f"rq-reconnect-{self.operation_id}.json").write_text(
                json.dumps(receipt, default=str, sort_keys=True, indent=2) + "\n", encoding="utf-8")
            # Pytest includes this bounded record in captured failure output;
            # local proof additionally retains the JSON before fixture teardown.
            print("RQ_RECONNECT_OBSERVATION=" + json.dumps(receipt, default=str, sort_keys=True))

        self.addCleanup(save_evidence)
        trace.append({"phase": "before-disconnect", "observation": observe()})
        proxy.disconnect()

        def expired_after_disconnect():
            state = _expiry_observation(self.redis, job, execution)
            expired = _natural_expiry_ready(state)
            receipt = first_worker.root_exit_receipt
            stopped = receipt.read_text(encoding="utf-8") if receipt.exists() else None
            if stopped not in (None, "REDIS_ERROR", "RETURNED"):
                raise AssertionError(f"Unexpected original worker exit: {stopped}")
            with proxy.lock:
                self.assertFalse(proxy.enabled)
                disconnected = not proxy.pairs
            return expired and disconnected and stopped is not None

        # Observe the captured Started member with Redis's own clock, its real
        # execution/reference expiry, and the original loop's exit. A single
        # PTTL snapshot cannot establish these conditions before startup cleanup.
        # The old maximum 150s retention + 30s margin remains a hard 180s bound.
        _wait_observed(expired_after_disconnect, observe, "natural-expiry-and-disconnect", trace,
                       seconds=NATURAL_EXPIRY_SECONDS)
        self.assertTrue(running(first_worker.horse), "original stale horse exited before fencing proof")
        proxy.reconnect()

        # A second real worker first performs dispatch/recovery and then RQ's
        # natural Started registry maintenance; no scores or SQL timestamps are
        # edited by the test.
        second_worker = self._start_worker("redis-disconnect-reclaim", proxy.url)
        trace.append({"phase": "replacement-worker-ready", "observation": observe()})

        # Avoid constructing a Store and loading the entire audit on every
        # 250ms poll. Release the read transaction before sleeping.
        columns = m.operations.c
        reclaim_query = select(columns.state, columns.attempt_count, columns.retry_count,
                               columns.error).where(columns.id == self.operation_id)

        def read_operation():
            with self.store.engine.connect() as connection:
                return dict(connection.execute(reclaim_query).mappings().one())

        _wait_for_reclaim(read_operation, observe, trace,
                          read_registry=read_rq_registry, seconds=RECLAIM_SECONDS)
        second_operation, second_audit = _operation_and_audit(self.database_url, self.operation_id)
        self.assertEqual(
            (second_operation["state"], second_operation["attempt_count"], second_operation["error"]),
            ("COMPLETED", 2, None),
        )
        self.assertIn("OPERATION_ATTEMPT_FINISHED", [action for action, _ in second_audit])
        Path(release_first).touch()
        _wait_observed(lambda: Path(marker_prefix + ".attempt-1-result").exists(), observe,
                       "stale attempt did not return after ownership was reclaimed", trace,
                       seconds=STALE_FENCE_SECONDS)
        stale_result = json.loads(Path(marker_prefix + ".attempt-1-result").read_text(encoding="utf-8"))
        self.assertEqual(stale_result["status"], "OWNERSHIP_EXPIRED")
        _wait_observed(lambda: job.get_status(refresh=True) == "finished", observe,
                       "reclaimed RQ delivery did not reach a terminal status", trace,
                       seconds=TERMINAL_STATUS_SECONDS)
        second_worker.__exit__()

        operation, audit = _operation_and_audit(self.database_url, self.operation_id)
        self.assertEqual(operation["state"], "COMPLETED")
        self.assertEqual(operation["attempt_count"], 2)
        self.assertEqual(operation["retry_count"], 1)
        self.assertEqual(_effect_snapshot(self.database_url, self.profile_id), before)
        starts = [payload for action, payload in audit if action == "OPERATION_ATTEMPT_STARTED"]
        self.assertEqual([entry["attempt_count"] for entry in starts], [1, 2])
        self.assertEqual(sum(action == "LEASE_RECOVERY" for action, _ in audit), 1)
        finishes = [payload for action, payload in audit if action == "OPERATION_ATTEMPT_FINISHED"]
        self.assertEqual(len(finishes), 1)
        self.assertEqual(finishes[0]["attempt_count"], 2)
        _assert_registry_state(self, self.redis, self.queue, self.operation_id)
        trace.append({"phase": "durable-result-and-stale-fencing-verified", "observation": observe()})


if __name__ == "__main__":
    unittest.main()
