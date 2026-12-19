"""MJ-REQ-004 regression for cold SSL-context construction in an owned RQ horse.

The injected stall is local to the forked workhorse. The real queued source
operation claims and persists its attempt before SourceTransport constructs
HTTPX's SSL context. The fixture fences all later DNS/socket/HTTP phases; this
test therefore measures the RQ hard timeout and durable lease recovery, not
cooperative cancellation inside the operation.
"""
from datetime import datetime
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from rq.job import Job
from sqlalchemy import select, func

from apps.api.main import create_app
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.provider_registry import DEFAULT_APPLICATION_ADAPTER_REGISTRY
from services.discovery.sources.registry import DEFAULT_SOURCE_ADAPTER_REGISTRY
import tests.integration.test_rq_workhorse_recovery as _recovery_base
from tests.integration.rq_workhorse_fixture import OwnedWorker, admit_redis, process_identity, running, until
import httpx._transports.default as httpx_default


_REGISTRY_MODULE = "tests.integration.test_source_trust_construction_recovery_004"
_child_hooks_installed = False
_ONE_JOB_WORKER = """
import os
from redis import Redis
from rq import Worker

redis = Redis.from_url(os.environ['MJOBS_REDIS_URL'], socket_connect_timeout=2, socket_timeout=10)
try:
    Worker([os.environ['MJOBS_WORKER_QUEUE']], connection=redis,
           job_monitoring_interval=1).work(burst=True, logging_level='INFO')
finally:
    redis.close()
"""


def _marker(name):
    root = Path(os.environ["MJOBS_OUTPUT_DIR"])
    (root / name).write_text("observed\n", encoding="ascii")


def _install_child_hooks():
    """Install only in the workhorse that imports this fixture registry."""
    global _child_hooks_installed
    if _child_hooks_installed:
        return
    _child_hooks_installed = True
    root = Path(os.environ["MJOBS_OUTPUT_DIR"])
    constructor_entered = root / "ssl-context-constructor-entered.txt"
    release = root / "release-ssl-context-stall.txt"

    def stalled_ssl_context(*_args, **_kwargs):
        constructor_entered.write_text("entered\n", encoding="ascii")
        # Model a non-Python-interruptible stall: block RQ's in-horse SIGALRM
        # death penalty (rq 2.12 raises JobTimeoutException at job.timeout in
        # the horse, which would otherwise finish the job at ~30s and never
        # reach the parent monitor's hard kill). SIGKILL from the parent
        # monitor cannot be blocked, so only the bounded hard kill ends this.
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        # This intentionally ignores the operation callback. RQ's own bounded
        # workhorse timeout must kill this child. The fallback is a second,
        # finite safety bound; if reached it raises without returning a live
        # context, and the negative network fences below still fail closed.
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline and not release.exists():
            time.sleep(0.05)
        raise RuntimeError("FIXTURE_SSL_CONTEXT_STALL_NOT_RELEASED")

    def forbidden_network(*_args, **_kwargs):
        _marker("forbidden-network-phase-entered.txt")
        raise AssertionError("Fixture must stop before DNS, TCP, or HTTP dispatch")

    httpx_default.create_ssl_context = stalled_ssl_context

    # These child-local fences make a broken RQ timeout incapable of reaching
    # system DNS, a socket, or an HTTP request. Their marker is asserted absent.
    from services.discovery.sources import http_transport

    http_transport._resolve = forbidden_network
    http_transport._Backend.connect_tcp = forbidden_network
    httpx_default.HTTPTransport.handle_request = forbidden_network


class SingleJobOwnedWorker(OwnedWorker):
    """Use the same owned process accounting without a competing outbox loop."""

    def __enter__(self):
        environment = {key: os.environ[key] for key in (
            "PATH", "HOME", "LANG", "TMPDIR", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
            if key in os.environ}
        environment.update(MJOBS_DATABASE_URL=self.store.url,
                           MJOBS_REDIS_URL=self.redis_url,
                           MJOBS_MOCK_ORIGIN=self.origin,
                           MJOBS_OUTPUT_DIR=str(self.root),
                           MJOBS_OPERATION_MODE="FIXTURE",
                           MJOBS_WORKER_QUEUE=self.queue,
                           MJOBS_WORKER_LOG_LEVEL=self.log_level,
                           MJOBS_OPERATION_TIMEOUT="30", PYTHONUNBUFFERED="1")
        self.log = self.log_path.open("w")
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-c", _ONE_JOB_WORKER],
                cwd=Path(__file__).resolve().parents[2], env=environment,
                stdout=self.log, stderr=self.log, start_new_session=True)
            self.identity = process_identity(self.process.pid)
            self.remember([self.identity])
            if (self.identity.group, self.identity.session) != (self.process.pid, self.process.pid):
                raise RuntimeError("Fresh one-job worker does not own its process session")
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_args):
        if self.process is not None and self.process.poll() is not None:
            # A burst worker exits after the one failed RQ execution. Its exact
            # captured identities must already be gone; never signal a reused PID.
            until(lambda: not any(running(owned) for owned in self.owned.values()),
                  "One-job RQ worker left an owned descendant", seconds=5)
            self.cleanup_verified = True
            if self.log:
                self.log.close()
            return
        super().__exit__(None, None, None)


def __getattr__(name):
    """Queue-safe registry hook invoked only by the explicitly tagged job."""
    if name == "SOURCE_ADAPTER_REGISTRY":
        _install_child_hooks()
        return DEFAULT_SOURCE_ADAPTER_REGISTRY
    if name == "APPLICATION_ADAPTER_REGISTRY":
        return DEFAULT_APPLICATION_ADAPTER_REGISTRY
    raise AttributeError(name)


@unittest.skipUnless(sys.platform == "linux", "NOT_RUN: real forking RQ worker requires Linux")
@unittest.skipUnless(os.environ.get("MJOBS_REDIS_URL"), "NOT_RUN: explicit disposable CI Redis absent")
class SourceTrustConstructionRecovery004Tests(unittest.TestCase):
    def setUp(self):
        # Reuse the exact admitted Redis/process ownership fixture and its
        # bounded cleanup rules without changing that shared helper.
        self.recovery = _recovery_base.RqWorkhorseRecoveryTests(
            methodName="test_abandoned_execution_maintenance_redelivers_to_fresh_production_workhorse")
        self.recovery.setUp()
        self.addCleanup(self.recovery.doCleanups)

    def test_cold_ssl_constructor_is_hard_timed_out_then_durably_requeued(self):
        fixture = self.recovery
        origin = "http://127.0.0.1:1"
        from tests.integration.test_spine import PROFILE

        profile = {**PROFILE, "id": "cold-ssl-" + uuid4().hex}
        app = create_app(fixture.store, origin, fixture.root, fixture.redis_url,
                         operation_mode="FIXTURE")

        from fastapi.testclient import TestClient

        with TestClient(app) as client:
            self.assertEqual(client.put("/profiles", json=profile).status_code, 200)
            response = client.put("/sources", json={
                "provider": "remoteok", "tenant": "default",
                "request_timeout": 2, "rate_limit": 600,
            })
            self.assertEqual(response.status_code, 200, response.text)
            source_id = response.json()["id"]
            admitted = client.post(f"/sources/{source_id}/collect", json={
                "profile_id": profile["id"], "request_id": uuid4().hex,
            })
            self.assertEqual(admitted.status_code, 202, admitted.text)

        operation_id = admitted.json()["operation_id"]
        fixture.operation_ids.add(operation_id)
        before = fixture.read(operation_id)
        self.assertEqual((before["kind"], before["state"], before["attempt_count"]),
                         ("DISCOVER", "QUEUED", 0))
        self.assertEqual(before["params"]["source_id"], source_id)
        self.assertEqual(before["entity_id"], profile["id"])

        # Use production outbox dispatch with only the per-job registry module
        # overridden. This avoids any shared fixture environment edits.
        with patch.dict(os.environ, {"MJOBS_OPERATION_TIMEOUT": "30"}):
            dispatched = __import__("workers.dispatch", fromlist=["dispatch_pending"]).dispatch_pending(
                fixture.store, fixture.redis_url, registry_module=_REGISTRY_MODULE)
        self.assertEqual(dispatched["count"], 1)
        job = Job.fetch(operation_id, connection=fixture.redis)
        self.assertEqual(job.func_name, "workers.tasks.execute_operation")
        self.assertEqual(job.args, (operation_id,))
        self.assertEqual(job.kwargs, {"registry_module": _REGISTRY_MODULE})
        self.assertEqual(job.timeout, 30)

        entered = fixture.root / "ssl-context-constructor-entered.txt"
        forbidden = fixture.root / "forbidden-network-phase-entered.txt"
        worker = SingleJobOwnedWorker(
            fixture.store, fixture.redis, fixture.redis_url, origin, fixture.root,
            "cold-ssl-constructor", queue="mjobs-discovery")
        fixture.workers.append(worker)
        with worker:
            until(worker.registered, "Owned production worker did not register")
            until(entered.exists, "Worker never reached the SSL-context constructor", seconds=10)
            execution = until(lambda: worker.capture_horse(job),
                              "Cold constructor did not remain inside its owned RQ workhorse", seconds=5)
            fixture.capture_execution(operation_id, execution)
            running = fixture.read(operation_id)
            self.assertEqual((running["state"], running["attempt_count"],
                              running["cancel_requested"]), ("RUNNING", 1, False))
            self.assertIsNotNone(running["lease_expires_at"])

            # The RQ monitor, rather than the cooperative operation callback,
            # must terminate the deliberately non-cooperative constructor.
            until(worker.monitor_kill_logged,
                  "RQ did not record its bounded hard workhorse timeout", seconds=125)
            until(lambda: job.get_status(refresh=True) == "failed",
                  "Hard-killed job did not record failed status after the monitor kill", seconds=10)
            still_running = fixture.read(operation_id)
            self.assertEqual(still_running["attempt_count"], 1)
            self.assertFalse(still_running["cancel_requested"])
            self.assertFalse(forbidden.exists(), "Network phase crossed the cold TLS constructor")
            until(lambda: worker.process.poll() is not None,
                  "One-job RQ worker did not exit after its bounded failed execution", seconds=5)
            self.assertEqual(worker.process.returncode, 0)

        if still_running["state"] == "RUNNING":
            lease_deadline = datetime.fromisoformat(
                still_running["lease_expires_at"]).timestamp()
            until(lambda: time.time() > lease_deadline + 0.1,
                  "Operation lease did not reach its bounded recovery boundary", seconds=75)
        with patch.dict(os.environ, {"MJOBS_OPERATION_TIMEOUT": "30"}):
            recovered = __import__("workers.dispatch", fromlist=["dispatch_pending"]).dispatch_pending(
                fixture.store, fixture.redis_url, registry_module=_REGISTRY_MODULE)
        self.assertEqual(recovered["count"], 1)
        self.assertFalse(forbidden.exists(), "Recovered queue entry dispatched network work")

        # A separately opened Store proves durable row/attempt/recovery readback.
        reopened = Store(fixture.store.url)
        try:
            with reopened.engine.connect() as connection:
                recovered_row = dict(connection.execute(select(m.operations).where(
                    m.operations.c.id == operation_id)).mappings().one())
                operation_count = connection.execute(select(func.count()).select_from(
                    m.operations).where(m.operations.c.id == operation_id)).scalar_one()
            self.assertEqual(operation_count, 1)
            self.assertEqual(recovered_row["id"], before["id"])
            self.assertEqual(recovered_row["kind"], before["kind"])
            self.assertEqual(recovered_row["params"], before["params"])
            self.assertEqual((recovered_row["state"], recovered_row["error"],
                              recovered_row["attempt_count"], recovered_row["retry_count"]),
                             ("QUEUED", "LEASE_EXPIRED", 1, 1))
            self.assertEqual(recovered_row["recovery_metadata"], {"action": "RESUME"})
            self.assertFalse(recovered_row["cancel_requested"])
            self.assertIsNone(recovered_row["lease_expires_at"])
        finally:
            reopened.engine.dispose()

        requeued = Job.fetch(operation_id, connection=fixture.redis)
        self.assertEqual(requeued.func_name, "workers.tasks.execute_operation")
        self.assertEqual(requeued.kwargs, {"registry_module": _REGISTRY_MODULE})
        self.assertEqual(requeued.timeout, 30)
        self.assertEqual(len(fixture.queue.get_job_ids()), 1)
