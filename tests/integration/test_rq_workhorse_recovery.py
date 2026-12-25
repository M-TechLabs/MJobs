"""MJ-REQ-008: abandoned Linux RQ execution -> durable outbox redelivery.

Only the explicitly configured disposable CI Redis is admitted. Natural expiry
and a new production worker must perform recovery; no registry/clock rewrites.
"""
from dataclasses import replace
from datetime import datetime
from contextlib import contextmanager
import asyncio
from functools import partial
import json
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient
import h11
import httpx
import pytest
from redis import Redis
from rq import Queue, Worker
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Job
from rq.registry import DeferredJobRegistry, ScheduledJobRegistry, StartedJobRegistry
from rq.results import Result
from sqlalchemy import select
import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol, RequestResponseCycle

from apps.api.main import create_app
from fixtures.mock_server import create_mock_app, fixture_server
from packages.persistence import models as m
from packages.persistence.store import Store
from services.applications.attempt_history import read_attempt_history
from services.discovery.pipeline import discover
from services.documents.generate import prepare
from tests.answer_review_fixtures import record_mock_slot_reviews
from tests.integration.test_spine import PROFILE
from tests.integration.verified_company_fixture import verify_discovered_jobs
from workers.dispatch import dispatch_pending
from tests.integration import rq_workhorse_fixture as workhorse_fixture

from tests.integration.rq_workhorse_fixture import (
    OwnedWorker, ProcessIdentity, admit_redis, process_identity, signal_owned, until,
)


@pytest.fixture
def browser_timeout_receipt(request, record_property):
    # The existing hosted workflow uploads JUnit XML. Preserve the sanitized
    # pre-teardown observation there even when the cleanup assertion passes.
    request.instance.record_browser_timeout_receipt = record_property


class MockResponseCompletionProtocol(H11Protocol):
    def on_response_complete(self):
        # Uvicorn can return normally from an ASGI send after a disconnect.
        # Its h11 cycle calls this hook only after writing EndOfMessage.
        # Read the current scope before the base method can handle a new request.
        complete = self.scope.get("mjobs_test_response_completed")
        if complete is not None:
            complete()
        super().on_response_complete()


class WorkhorseFixtureAdmissionTests(unittest.TestCase):
    def test_held_mock_response_completion_excludes_a_silently_dropped_final_send(self):
        async def exercise():
            for disconnected in (False, True):
                with self.subTest(disconnected=disconnected):
                    finished = Mock()
                    scope = {"headers": [], "method": "GET", "mjobs_test_response_completed": finished}
                    protocol = MockResponseCompletionProtocol.__new__(MockResponseCompletionProtocol)
                    protocol.scope = scope
                    conn = h11.Connection(h11.SERVER)
                    conn.receive_data(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
                    conn.next_event()  # Request
                    conn.next_event()  # EndOfMessage
                    cycle = RequestResponseCycle(
                        scope=scope, conn=conn, transport=Mock(), flow=SimpleNamespace(write_paused=False),
                        logger=Mock(), access_logger=Mock(), access_log=False, default_headers=[],
                        message_event=asyncio.Event(), on_response=protocol.on_response_complete,
                    )
                    await cycle.send({"type": "http.response.start", "status": 200})
                    await cycle.send({"type": "http.response.body", "body": b"held", "more_body": True})
                    finished.assert_not_called()
                    cycle.disconnected = disconnected
                    with patch.object(H11Protocol, "on_response_complete"):
                        await cycle.send({"type": "http.response.body", "more_body": False})
                    self.assertEqual(cycle.response_complete, not disconnected)
                    self.assertEqual(finished.call_count, int(not disconnected))

        asyncio.run(exercise())

    def test_redelivery_budget_uses_natural_registry_pttl_without_mutation(self):
        redis = Mock()
        job = SimpleNamespace(execution_registry=SimpleNamespace(key="rq:executions:owned-job"))
        for pttl, seconds in ((59001, 89.001), (0, 30), (-2, 30)):
            with self.subTest(pttl=pttl):
                redis.reset_mock()
                redis.pttl.return_value = pttl
                self.assertAlmostEqual(workhorse_fixture.redelivery_seconds(redis, job), seconds)
                self.assertEqual(redis.mock_calls, [unittest.mock.call.pttl("rq:executions:owned-job")])
        for pttl in (-1, -3, 150001):
            with self.subTest(pttl=pttl), self.assertRaisesRegex(RuntimeError, "TTL"):
                redis.pttl.return_value = pttl
                workhorse_fixture.redelivery_seconds(redis, job)

    def test_capture_horse_retries_transient_missing_job_hash_and_remains_bounded(self):
        fixture = OwnedWorker(None, Mock(), "redis://127.0.0.1:6379/0",
                              "http://127.0.0.1:1", Path("."), "capture-retry")
        fixture.identity = ProcessIdentity(100, 50, 100, 100, 1000)
        fixture.process = SimpleNamespace(pid=100)
        horse = ProcessIdentity(200, 100, 200, 100, 2000)
        worker = SimpleNamespace(name="replacement-worker",
                                 get_current_job_id=Mock(return_value="owned-job"))
        execution = SimpleNamespace(id="replacement-execution", job_id="owned-job",
                                    worker_name=worker.name)
        job = SimpleNamespace(id="owned-job", worker_name=worker.name, refresh=Mock(),
                              get_status=Mock(side_effect=[InvalidJobOperation("transient missing hash"),
                                                           "started"]),
                              get_executions=Mock(return_value=[execution]))

        with patch.object(fixture, "registered", return_value=worker), patch(
                "tests.integration.rq_workhorse_fixture.descendants", side_effect=[[horse], []]):
            captured = until(lambda: fixture.capture_horse(job),
                             "Replacement execution did not appear after transient missing hash", seconds=.5)

        self.assertIs(captured, execution)
        self.assertEqual(job.get_status.call_count, 2)
        self.assertEqual(fixture.horse, horse)

        job.get_status.side_effect = None
        job.get_status.return_value = "started"
        job.refresh.side_effect = [NoSuchJobError("transient missing hash"), None]
        with patch.object(fixture, "registered", return_value=worker), patch(
                "tests.integration.rq_workhorse_fixture.descendants", side_effect=[[horse], []]):
            captured = until(lambda: fixture.capture_horse(job),
                             "Replacement execution did not survive transient refresh gap", seconds=.5)
        self.assertIs(captured, execution)

        job.refresh.side_effect = None
        job.get_status.side_effect = InvalidJobOperation("job hash remains absent")
        with patch.object(fixture, "registered", return_value=worker):
            with self.assertRaisesRegex(AssertionError, "replacement job hash stayed unavailable"):
                until(lambda: fixture.capture_horse(job),
                      "replacement job hash stayed unavailable", seconds=.1)

    def test_cleanup_only_prunes_captured_expired_references_after_complete_tree_death(self):
        redis, worker = Mock(), Mock(spec=OwnedWorker)
        job = SimpleNamespace(id="owned-job", connection=redis,
                              execution_registry=SimpleNamespace(key="rq:executions:owned-job"),
                              started_job_registry=SimpleNamespace(key="rq:wip:mjobs-discovery"), delete=Mock())
        redis.zrange.return_value = [b"captured"]
        redis.zscan_iter.return_value = [(b"owned-job:captured", 999)]
        redis.pttl.return_value = -2
        workhorse_fixture.delete_owned_job(job, {"captured"}, [worker])
        worker.assert_stopped.assert_called_once()
        self.assertEqual(redis.zrem.call_args_list, [
            unittest.mock.call("rq:executions:owned-job", "captured"),
            unittest.mock.call("rq:wip:mjobs-discovery", "owned-job:captured")])
        redis.pttl.assert_called_once_with("rq:execution:owned-job:captured")
        job.delete.assert_called_once()
        for members, ttl, stopped in (([b"unknown"], -2, True), ([b"captured"], -1, True),
                                      ([b"captured"], -2, False)):
            with self.subTest(members=members, ttl=ttl, stopped=stopped):
                redis.reset_mock()
                job.delete.reset_mock()
                redis.zrange.return_value, redis.pttl.return_value = members, ttl
                worker.assert_stopped.side_effect = None if stopped else RuntimeError("live owned tree")
                with self.assertRaises(RuntimeError):
                    workhorse_fixture.delete_owned_job(job, {"captured"}, [worker])
                redis.zrem.assert_not_called()
                job.delete.assert_not_called()
        worker.assert_stopped.side_effect = None
        redis.zrange.return_value, redis.pttl.return_value = [b"captured"], 123
        redis.reset_mock()
        workhorse_fixture.delete_owned_job(job, {"captured"}, [worker])
        # Normal Job.delete owns still-live hashes; explicit started cleanup is
        # independent of execution hash/reference expiry.
        redis.zrem.assert_called_once_with("rq:wip:mjobs-discovery", "owned-job:captured")
        job.delete.assert_called_once()

    def test_pinned_rq_started_job_cleanup_removes_captured_wip_even_without_execution_registry(self):
        # No compatible local Redis fixture is available. Keep the pinned RQ
        # Job.delete/registry implementations real; model only Redis commands.
        for scenario in ("reference_present", "registry_absent", "unknown_started", "live_tree"):
            with self.subTest(scenario=scenario):
                redis, worker = Mock(spec=Redis), Mock(spec=OwnedWorker)
                job = Job("owned-job", connection=redis)
                job.origin = "mjobs-discovery"
                reference_key = job.execution_registry.key
                started_key = job.started_job_registry.key
                score = time.time() + 60
                sets = {reference_key: {b"captured": score} if scenario == "reference_present" else {},
                        started_key: {b"owned-job:captured": score, b"other-job:unrelated": score}}
                if scenario == "unknown_started":
                    sets[started_key][b"owned-job:unknown"] = score
                if scenario == "live_tree":
                    worker.assert_stopped.side_effect = RuntimeError("live owned tree")

                def zrange(key, start, end):
                    return sorted(sets.get(key, {}))[start:None if end == -1 else end + 1]

                def zrem(key, *members):
                    target = sets.setdefault(key, {})
                    for member in members:
                        target.pop(member.encode() if isinstance(member, str) else member, None)

                def expire_scores(key, minimum, maximum):
                    for member, expiry in list(sets.get(key, {}).items()):
                        if minimum <= expiry <= maximum:
                            sets[key].pop(member)

                redis.zrange.side_effect = zrange
                redis.zrem.side_effect = zrem
                redis.zremrangebyscore.side_effect = expire_scores
                redis.zscan_iter.side_effect = lambda key, match: (
                    (member, expiry) for member, expiry in sets[key].items()
                    if member.startswith(b"owned-job:"))
                redis.hget.return_value = b"started"
                redis.hgetall.return_value = {}  # Captured execution hash naturally expired.
                redis.pttl.return_value = -2
                redis.delete.side_effect = lambda *keys: [sets.pop(key, None) for key in keys]
                with patch.object(job, "delete", wraps=job.delete) as delete:
                    if scenario in {"unknown_started", "live_tree"}:
                        with self.assertRaises(RuntimeError):
                            workhorse_fixture.delete_owned_job(job, {"captured"}, [worker])
                        delete.assert_not_called()
                        redis.zrem.assert_not_called()
                        redis.delete.assert_not_called()
                        self.assertIn(b"owned-job:captured", sets[started_key])
                        continue
                    workhorse_fixture.delete_owned_job(job, {"captured"}, [worker])
                    delete.assert_called_once_with()
                self.assertEqual(sets[started_key], {b"other-job:unrelated": score},
                                 "Pinned Job.delete left the captured still-started composite key")
                worker.assert_stopped.assert_called_once()

    def test_recovery_requires_observed_maintenance_before_natural_grace_completion(self):
        case = RqWorkhorseRecoveryTests("test_abandoned_execution_maintenance_redelivers_to_fresh_production_workhorse")
        case.redis = Mock()
        case.redis.pttl.return_value = 60000
        for outcome in ("recovered", "sql_pending_then_recovered",
                        "rq_finished_sql_pending_then_recovered",
                        "finished_without_maintenance", "wrong_failure", "never_redelivered"):
            with self.subTest(outcome=outcome):
                clock = [0.0]
                missing_once = [False]
                reads = []

                def rq_state():
                    return "finished" if outcome in {
                        "recovered", "sql_pending_then_recovered",
                        "rq_finished_sql_pending_then_recovered",
                    } and clock[0] >= 60 else "failed"

                def status(**_kwargs):
                    if outcome == "finished_without_maintenance":
                        return "finished"
                    if outcome in {"recovered", "sql_pending_then_recovered",
                                   "rq_finished_sql_pending_then_recovered"} and clock[0] >= 60 and not missing_once[0]:
                        missing_once[0] = True
                        raise InvalidJobOperation("Stable-ID delete/enqueue gap")
                    return rq_state()

                def read(_identifier):
                    pending_until = 30 if outcome == "sql_pending_then_recovered" else 75
                    state = "QUEUED" if outcome in {
                        "sql_pending_then_recovered",
                        "rq_finished_sql_pending_then_recovered",
                    } and clock[0] < pending_until else "COMPLETED"
                    reads.append((clock[0], state, rq_state()))
                    return {"state": state}

                job = SimpleNamespace(execution_registry=SimpleNamespace(key="rq:executions:owned"),
                                      get_status=status, refresh=lambda: None,
                                      exc_info="OtherError" if outcome == "wrong_failure" else "AbandonedJobError")
                with patch("time.monotonic", side_effect=lambda: clock[0]), patch(
                        "time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), patch.object(
                        case, "read", side_effect=read), patch.object(
                        case, "recovery_snapshot", return_value={"owned_status": "synthetic"}), patch("builtins.print") as output:
                    if outcome in {"recovered", "sql_pending_then_recovered",
                                   "rq_finished_sql_pending_then_recovered"}:
                        case.await_recovery("owned", job, "COMPLETED")
                        if outcome == "sql_pending_then_recovered":
                            self.assertTrue(any(timestamp < 30 and sql_state == "QUEUED"
                                                for timestamp, sql_state, _rq_state in reads))
                            self.assertTrue(any(timestamp >= 30 and sql_state == "COMPLETED"
                                                for timestamp, sql_state, _rq_state in reads))
                            self.assertTrue(missing_once[0], "Completion was accepted without exercising the transient RQ gap")
                        if outcome == "rq_finished_sql_pending_then_recovered":
                            self.assertTrue(any(timestamp < 75 and sql_state == "QUEUED"
                                                and rq_status == "finished"
                                                for timestamp, sql_state, rq_status in reads),
                                            "No observation separated RQ completion from SQL completion")
                            self.assertGreaterEqual(clock[0], 75)
                            self.assertTrue(missing_once[0], "Completion was accepted without exercising the transient RQ gap")
                        self.assertGreaterEqual(clock[0], 60)
                        self.assertLess(clock[0], 90)
                        self.assertTrue(missing_once[0])
                        output.assert_not_called()
                    else:
                        with self.assertRaises(AssertionError):
                            case.await_recovery("owned", job, "COMPLETED")
                        self.assertLessEqual(clock[0], 90.1)
                        output.assert_called_once()

    def test_recovery_refreshes_grace_deadline_after_abandoned_execution_maintenance(self):
        case = RqWorkhorseRecoveryTests("test_abandoned_execution_maintenance_redelivers_to_fresh_production_workhorse")
        case.redis = Mock()
        case.redis.pttl.side_effect = (1000, 59000, 59000)
        clock = [0.0]
        deadline_seen = []

        def status(**_kwargs):
            return "finished" if clock[0] >= 60 else "failed"

        job = SimpleNamespace(execution_registry=SimpleNamespace(key="rq:executions:owned"),
                              get_status=status, refresh=lambda: None,
                              exc_info="AbandonedJobError")

        def observe_replacement(deadline):
            deadline_seen.append(deadline)
            self.assertGreaterEqual(deadline - clock[0], 80,
                                    "Replacement execution must receive its refreshed natural grace")

        with patch("time.monotonic", side_effect=lambda: clock[0]), patch(
                "time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), patch.object(
                case, "read", return_value={"state": "COMPLETED"}), patch.object(
                case, "recovery_snapshot", return_value={"owned_status": "synthetic"}), patch(
                "builtins.print") as output:
            case.await_recovery("owned", job, "COMPLETED", on_abandoned=observe_replacement)

        self.assertEqual(len(deadline_seen), 1)
        self.assertGreaterEqual(clock[0], 60)
        self.assertLess(clock[0], 90)
        self.assertEqual(case.redis.pttl.call_count, 3)
        output.assert_not_called()

    @contextmanager
    def signals(self):
        with patch("os.pidfd_open", create=True, return_value=987), patch(
                "signal.pidfd_send_signal", create=True) as send, patch("os.close") as close:
            yield send
        close.assert_called_once_with(987)

    def test_only_explicit_disposable_ci_redis_is_admitted(self):
        self.assertEqual(admit_redis("redis://127.0.0.1:6379/0"),
                         "redis://127.0.0.1:6379/0")
        self.assertEqual(admit_redis("redis://127.0.0.1:6379/1"),
                         "redis://127.0.0.1:6379/1")
        self.assertEqual(admit_redis("redis://127.0.0.1:6379/15"),
                         "redis://127.0.0.1:6379/15")
        for target in (None, "", "redis://remote.invalid:6379/0",
                       "redis://127.0.0.1:6379/16", "redis://127.0.0.1:6379/",
                       "redis://127.0.0.1:6379/format", "redis://127.0.0.1:6380/0",
                       "redis://user:secret@127.0.0.1:6379/0",
                       "redis://127.0.0.1:6379/0?db=0",
                       "redis://127.0.0.1:6379/0#fragment"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                admit_redis(target)

    def test_linux_stat_parser_handles_spaces_and_parentheses_in_process_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "123").mkdir()
            fields = ["S", "100", "100", "100"] + ["0"] * 15 + ["87654"]
            (root / "123" / "stat").write_text("123 (worker (fixture)) " + " ".join(fields))
            self.assertEqual(process_identity(123, proc=root),
                             ProcessIdentity(123, 100, 100, 100, 87654))

    def test_running_treats_proc_stat_process_lookup_race_as_gone(self):
        owned = ProcessIdentity(123, 100, 100, 100, 87654)
        with patch.object(Path, "read_text", side_effect=ProcessLookupError(3, "No such process")):
            self.assertFalse(workhorse_fixture.running(owned))

    def test_bounded_workhorse_exit_wait_tolerates_result_commit_and_times_out(self):
        owned = ProcessIdentity(123, 100, 100, 100, 87654)
        message = "DISCOVER workhorse did not exit within 5s after result"
        clock = [0.0]
        outcomes = iter([True, False])

        def sleep(seconds):
            clock[0] += seconds

        with patch("tests.integration.rq_workhorse_fixture.time.monotonic",
                   side_effect=lambda: clock[0]), patch(
                "tests.integration.rq_workhorse_fixture.time.sleep", side_effect=sleep), patch(
                "tests.integration.rq_workhorse_fixture.running",
                side_effect=lambda _owned: next(outcomes)):
            self.assertTrue(workhorse_fixture.until(
                lambda: not workhorse_fixture.running(owned), message, seconds=5))
        self.assertEqual(clock[0], 0.05)

        clock[0] = 0.0
        with patch("tests.integration.rq_workhorse_fixture.time.monotonic",
                   side_effect=lambda: clock[0]), patch(
                "tests.integration.rq_workhorse_fixture.time.sleep", side_effect=sleep), patch(
                "tests.integration.rq_workhorse_fixture.running", return_value=True):
            with self.assertRaisesRegex(AssertionError, "did not exit within 5s"):
                workhorse_fixture.until(
                    lambda: not workhorse_fixture.running(owned), message, seconds=5)
        self.assertGreaterEqual(clock[0], 5)
        self.assertLess(clock[0], 5.1)

    def test_reused_pid_or_changed_session_is_never_signalled(self):
        owned = ProcessIdentity(123, 100, 100, 100, 87654)
        for changed in (replace(owned, started=87655), replace(owned, session=999),
                        replace(owned, group=999)):
            with self.subTest(changed=changed), patch(
                    "tests.integration.rq_workhorse_fixture.process_identity", return_value=changed), self.signals() as kill:
                with self.assertRaisesRegex(RuntimeError, "identity changed"):
                    signal_owned(owned, signal.SIGTERM)
                kill.assert_not_called()

    def test_orphaned_owned_horse_retains_identity_but_missing_process_is_ignored(self):
        owned = ProcessIdentity(123, 100, 100, 100, 87654)
        with patch("tests.integration.rq_workhorse_fixture.process_identity",
                   return_value=replace(owned, parent=1)), self.signals() as kill:
            self.assertTrue(signal_owned(owned, signal.SIGTERM))
            kill.assert_called_once_with(987, signal.SIGTERM)
        for vanished in (FileNotFoundError, ProcessLookupError):
            with self.subTest(vanished=vanished), patch(
                    "tests.integration.rq_workhorse_fixture.process_identity",
                    side_effect=vanished), self.signals() as kill:
                self.assertFalse(signal_owned(owned, signal.SIGTERM))
                kill.assert_not_called()

    def test_public_admission_replay_cancel_and_fresh_readback_need_no_redis(self):
        with tempfile.TemporaryDirectory(prefix="mjobs-rq-admission-") as directory:
            root = Path(directory)
            url = f"sqlite:///{(root / 'admission.db').as_posix()}"
            store = Store(url)
            reopened = Store(url)
            try:
                store.migrate()
                store.bind_workspace_mode("FIXTURE")
                with patch("workers.dispatch.Redis.from_url", side_effect=AssertionError(
                        "Public admission must persist before queue I/O")):
                    with TestClient(create_app(store, "http://127.0.0.1:1", root,
                                              operation_mode="FIXTURE")) as client:
                        self.assertEqual(client.put("/profiles", json=PROFILE).status_code, 200)
                        payload = {"profile_id": PROFILE["id"], "request_id": uuid4().hex}
                        response = client.post("/discovery", json=payload)
                        self.assertEqual(response.status_code, 202, response.text)
                        identifier = response.json()["operation_id"]
                        self.assertEqual(client.post("/discovery", json=payload).json()["operation_id"], identifier)
                        cancelled = client.post(f"/operations/{identifier}/cancel")
                        self.assertEqual(cancelled.status_code, 202, cancelled.text)
                        self.assertEqual(cancelled.json()["state"], "CANCELLED")
                    with TestClient(create_app(reopened, "http://127.0.0.1:1", root,
                                              operation_mode="FIXTURE")) as fresh:
                        saved = fresh.get(f"/operations/{identifier}").json()
                        self.assertEqual((saved["state"], saved["attempt_count"]), ("CANCELLED", 0))
                        replay = fresh.post("/discovery", json=payload)
                        self.assertEqual(replay.json(), {"operation_id": identifier, "state": "CANCELLED"})
                self.assertEqual(reopened.count("worker_operations"), 1)
            finally:
                reopened.engine.dispose()
                store.engine.dispose()

    def test_horse_binding_accepts_rq_new_group_and_rejects_unowned_ancestry(self):
        fixture = OwnedWorker(None, None, "redis://127.0.0.1:6379/0", "http://127.0.0.1:1", Path("."), "guard")
        fixture.process = SimpleNamespace(pid=100)
        fixture.identity = ProcessIdentity(100, 50, 100, 100, 87653)
        worker = SimpleNamespace(name="owned-worker", get_current_job_id=lambda: "owned-job")
        execution = SimpleNamespace(worker_name="owned-worker")
        job = SimpleNamespace(id="owned-job", worker_name="owned-worker", refresh=lambda: None,
                              get_status=lambda **_kwargs: "started", get_executions=lambda: [execution])
        horse = ProcessIdentity(123, 100, 123, 100, 87654)
        with patch.object(fixture, "registered", return_value=worker):
            with patch("tests.integration.rq_workhorse_fixture.descendants", side_effect=[[horse], []]) as inventory:
                self.assertIs(fixture.capture_horse(job), execution)
                self.assertEqual(fixture.horse, horse)
                self.assertEqual(inventory.call_args_list,
                                 [unittest.mock.call(fixture.identity), unittest.mock.call(horse)])
            for changed in (replace(horse, parent=999), replace(horse, group=999),
                            replace(horse, session=999)):
                with self.subTest(changed=changed), patch(
                        "tests.integration.rq_workhorse_fixture.descendants", return_value=[changed]):
                    with self.assertRaisesRegex(AssertionError, "workhorse|ancestry/session"):
                        fixture.capture_horse(job)

    def test_control_worker_must_finish_startup_maintenance_before_teardown(self):
        fixture = OwnedWorker(None, Mock(), "redis://127.0.0.1:6379/0",
                              "http://127.0.0.1:1", Path("."), "idle")
        fixture.process = SimpleNamespace(pid=100, poll=lambda: None)
        worker = SimpleNamespace(get_state=Mock(side_effect=["started", "started", "idle"]))
        with patch.object(fixture, "registered", return_value=worker):
            settled = until(fixture.idle_after_startup_maintenance,
                            "control worker did not settle", seconds=.5)
        self.assertIs(settled, worker)
        self.assertEqual(worker.get_state.call_count, 3)

        worker.get_state = Mock(return_value="started")
        with patch.object(fixture, "registered", return_value=worker):
            with self.assertRaisesRegex(AssertionError, "control worker did not settle"):
                until(fixture.idle_after_startup_maintenance,
                      "control worker did not settle", seconds=.1)

    def test_busy_worker_failure_before_horse_capture_stops_all_owned_processes(self):
        self.cleanup_scenario()

    def test_horse_exits_between_inventory_and_freeze_without_losing_live_orphan(self):
        for terminal in ("Z", "gone"):
            with self.subTest(terminal=terminal):
                self.cleanup_scenario(horse_exit=terminal)

    def test_already_orphaned_retained_browser_is_stopped_before_tree_is_sealed(self):
        self.cleanup_scenario(already_orphaned=True)

    def cleanup_scenario(self, *, horse_exit=None, already_orphaned=False):
        fixture = OwnedWorker(None, None, "redis://127.0.0.1:6379/0", "http://127.0.0.1:1", Path("."), "failure")
        parent = ProcessIdentity(100, 50, 100, 100, 1000)
        horse = ProcessIdentity(123, 100, 123, 100, 1001)
        browser = ProcessIdentity(234, 123, 123, 100, 1002)
        live = {100: parent, 123: horse, 234: browser}
        sent = []

        def send(owned, sig):
            sent.append((owned.pid, sig))
            if owned.pid not in live:
                return False
            if sig == 9:
                live.pop(owned.pid, None)
            elif sig == 19:
                if owned.pid == 123 and horse_exit:
                    if horse_exit == "gone":
                        live.pop(123)
                    else:
                        live[123] = replace(live[123], state=horse_exit)
                    # A child can outlive its terminal horse. Preserve its
                    # identity even though it is now outside the root's tree.
                    live[234] = replace(live[234], parent=1)
                    live[345] = ProcessIdentity(345, 234, 123, 100, 1003)
                else:
                    live[owned.pid] = replace(live[owned.pid], state="T")
            return True

        def wait(**_kwargs):
            if 100 in live:
                raise subprocess.TimeoutExpired("synthetic owned worker", 5)
            return -9

        def identity(pid):
            if pid not in live:
                raise FileNotFoundError
            return live[pid]

        def inventory(parent, *, retain=None):
            found = [owned for owned in live.values() if owned.parent == parent.pid]
            for child in list(found):
                found.extend(inventory(child))
            if retain is not None:
                retain(found)
            return found

        fixture.identity, fixture.log = parent, Mock()
        fixture.process = SimpleNamespace(pid=100, poll=lambda: None if 100 in live else -9, wait=wait)
        fixture.worker = Mock()
        # Simulates either an early assertion failure or a busy replacement:
        # capture_horse() has never run, so both fields are initially empty.
        self.assertIsNone(fixture.horse)
        self.assertEqual(fixture.children, [])
        if already_orphaned:
            live.pop(123)
            live[234] = replace(browser, parent=1)
            fixture.remember([horse, browser])
        with patch("signal.SIGKILL", 9, create=True), patch("signal.SIGSTOP", 19, create=True), patch(
                "tests.integration.rq_workhorse_fixture.signal_owned", side_effect=send), patch(
                "tests.integration.rq_workhorse_fixture.descendants", side_effect=inventory), patch(
                "tests.integration.rq_workhorse_fixture.process_identity", side_effect=identity):
            if already_orphaned:
                fixture.freeze_tree()
                self.assertTrue(fixture.tree_sealed)
                self.assertEqual(live[234].state, "T", "A retained orphan can still fork after sealing")
            fixture.__exit__(AssertionError, AssertionError("synthetic early failure"), None)
            fixture.assert_stopped()
        self.assertEqual(live, {}, "Failure cleanup leaked an uncaptured workhorse/browser")
        self.assertTrue({123, 234}.issubset({pid for pid, sig in sent if sig == 9}))
        fixture.worker.register_death.assert_called_once()
        fixture.log.close.assert_called_once()

    def test_unverified_or_live_cleanup_cannot_authorize_fixture_deletion(self):
        fixture = OwnedWorker(None, None, "redis://127.0.0.1:6379/0", "http://127.0.0.1:1", Path("."), "failure")
        with self.assertRaisesRegex(RuntimeError, "preserve fixture"):
            fixture.assert_stopped()
        case = RqWorkhorseRecoveryTests("test_abandoned_execution_maintenance_redelivers_to_fresh_production_workhorse")
        case.workers, case.operation_ids, case.root = [fixture], {"owned-job"}, Path("unused-fixture")
        with patch("rq.job.Job.exists") as exists, patch("shutil.rmtree") as remove:
            with self.assertRaisesRegex(RuntimeError, "preserve fixture"):
                case.delete_owned_jobs()
            with self.assertRaisesRegex(RuntimeError, "preserve fixture"):
                case.delete_owned_directory()
            exists.assert_not_called()
            remove.assert_not_called()
        fixture.cleanup_verified = True
        fixture.remember([ProcessIdentity(100, 50, 100, 100, 1000)])
        with patch("tests.integration.rq_workhorse_fixture.running", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "preserve fixture"):
                fixture.assert_stopped()


@unittest.skipUnless(sys.platform == "linux", "NOT_RUN: real forking RQ worker requires Linux")
@unittest.skipUnless(os.environ.get("MJOBS_REDIS_URL"), "NOT_RUN: explicit disposable CI Redis absent")
class RqWorkhorseRecoveryTests(unittest.TestCase):
    WORKER_ADMISSION_SECONDS = 90

    def setUp(self):
        self.redis_url = admit_redis(os.environ["MJOBS_REDIS_URL"])
        self.redis = Redis.from_url(self.redis_url, socket_connect_timeout=2, socket_timeout=2)
        self.addCleanup(self.redis.close)
        self.redis.ping()  # Configured-but-unavailable is a failure, never a skip.
        self.queue = Queue("mjobs-discovery", connection=self.redis)
        for queue_name in ("mjobs-discovery", "mjobs-application"):
            queue = Queue(queue_name, connection=self.redis)
            self.assertEqual(queue.get_job_ids(), [], "Refusing preexisting queued work")
            for registry in (StartedJobRegistry, DeferredJobRegistry, ScheduledJobRegistry):
                self.assertEqual(registry(queue_name, connection=self.redis).get_job_ids(
                    cleanup=False), [], "Refusing preexisting active or scheduled work")
            self.assertEqual(self.redis.llen(queue.intermediate_queue_key), 0)
        self.assertFalse([worker for worker in Worker.all(connection=self.redis)
                          if set(worker.queue_names()) & {"mjobs-discovery", "mjobs-application"}],
                         "Refusing another worker's queue")
        self.workers = []
        self.root = Path(tempfile.mkdtemp(prefix="mjobs-workhorse-"))
        self.addCleanup(self.delete_owned_directory)
        self.store = Store(f"sqlite:///{(self.root / 'operation.db').as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.migrate()
        self.store.bind_workspace_mode("FIXTURE")
        self.operation_ids = set()
        self.captured_executions = {}
        self.job_cleanup_verified = False
        self.addCleanup(self.delete_owned_jobs)

    def delete_owned_jobs(self):
        self.assert_workers_stopped()
        for identifier in self.operation_ids:
            if Job.exists(identifier, connection=self.redis):
                workhorse_fixture.delete_owned_job(
                    Job.fetch(identifier, connection=self.redis),
                    self.captured_executions.get(identifier, set()), self.workers)
        self.job_cleanup_verified = True

    def assert_workers_stopped(self):
        for worker in self.workers:
            worker.assert_stopped()

    def delete_owned_directory(self):
        self.assert_workers_stopped()
        if not self.job_cleanup_verified:
            raise RuntimeError("Job cleanup unverified; preserve fixture directory")
        shutil.rmtree(self.root)

    def capture_execution(self, identifier, execution):
        self.assertEqual(execution.job_id, identifier)
        self.captured_executions.setdefault(identifier, set()).add(execution.id)

    def recovery_snapshot(self, identifier, job):
        """Bounded, own-job metadata only: never params, exception text or logs."""
        row = self.read(identifier)
        members = self.redis.zrange(job.execution_registry.key, 0, 7)
        references = sorted(set(value.decode() for value in members)
                            | self.captured_executions.get(identifier, set()))[:8]
        return {"operation_id": identifier,
                "sql": {key: row[key] for key in ("state", "attempt_count", "error")},
                "rq_status": job.get_status(refresh=True),
                "reference_pttl_ms": self.redis.pttl(job.execution_registry.key),
                "reference_count": self.redis.zcard(job.execution_registry.key),
                "executions": [{"id": member,
                    "hash_pttl_ms": self.redis.pttl(f"rq:execution:{identifier}:{member}"),
                    "started_score": self.redis.zscore(job.started_job_registry.key, f"{identifier}:{member}")}
                    for member in references]}

    def await_recovery(self, identifier, job, state, *, on_abandoned=None):
        # Replacement startup performs actual RQ maintenance. Its FAILED state
        # must be observed before the outbox can delete/recreate this stable ID.
        # The execution hash expires at <=90s, but RQ's reference survives <=150s;
        # Job.delete cannot fetch that hash during the remaining natural grace.
        snapshots = []
        try:
            deadline = time.monotonic() + workhorse_fixture.redelivery_seconds(self.redis, job)
            snapshots.append(self.recovery_snapshot(identifier, job))

            def abandoned():
                if job.get_status(refresh=True) != "failed":
                    return False
                job.refresh()
                return job.get_status(refresh=False) == "failed" and "AbandonedJobError" in (job.exc_info or "")

            until(abandoned, "Replacement never exposed actual abandoned-job maintenance", seconds=10)
            snapshots.append(self.recovery_snapshot(identifier, job))
            # RQ maintenance can add a replacement execution reference and
            # refresh the registry TTL. The pre-maintenance TTL is no longer
            # the natural grace deadline for the job we are now observing.
            deadline = time.monotonic() + workhorse_fixture.redelivery_seconds(self.redis, job)
            if on_abandoned is not None:
                on_abandoned(deadline)

            # The callback may observe the replacement workhorse registering
            # its execution, which can refresh the natural reference TTL again.
            deadline = time.monotonic() + workhorse_fixture.redelivery_seconds(self.redis, job)

            def finished():
                if self.read(identifier)["state"] != state:
                    return False
                try:
                    return job.get_status(refresh=True) == "finished"
                except InvalidJobOperation:
                    # The production outbox deletes/recreates this exact stable
                    # ID. Its brief absence is neither completion nor failure.
                    return False

            until(finished,
                  "Natural execution-reference grace/redelivery did not settle",
                  seconds=max(0, deadline - time.monotonic()))
        except Exception:
            try:
                snapshots.append(self.recovery_snapshot(identifier, job))
            except Exception as error:
                snapshots.append({"snapshot_error_class": type(error).__name__})
            print("OWNED_RQ_RECOVERY " + json.dumps(snapshots, sort_keys=True))
            raise

    def worker(self, origin, suffix, *, queue="mjobs-discovery", log_level="WARNING"):
        worker = OwnedWorker(self.store, self.redis, self.redis_url, origin, self.root, suffix,
                             queue=queue, log_level=log_level)
        self.workers.append(worker)
        return worker

    def read(self, identifier):
        with self.store.engine.connect() as connection:
            return dict(connection.execute(select(m.operations).where(
                m.operations.c.id == identifier)).mappings().one())

    def client(self, store, origin):
        return TestClient(create_app(store, origin, self.root, self.redis_url,
                                     operation_mode="FIXTURE"))

    def admit(self, client):
        profile = {**PROFILE, "id": "rq-horse-" + uuid4().hex}
        response = client.put("/profiles", json=profile)
        self.assertEqual(response.status_code, 200, response.text)
        payload = {"profile_id": profile["id"], "request_id": uuid4().hex}
        response = client.post("/discovery", json=payload)
        self.assertEqual(response.status_code, 202, response.text)
        identifier = response.json()["operation_id"]
        self.operation_ids.add(identifier)
        self.assertEqual(client.get(f"/operations/{identifier}").json()["state"], "QUEUED")
        return identifier, payload

    def test_abandoned_execution_maintenance_redelivers_to_fresh_production_workhorse(self):
        entered, release = threading.Event(), threading.Event()
        replacement_entered, replacement_release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.addCleanup(replacement_release.set)
        app = create_mock_app()
        board_requests = []
        execution_receipt = []

        @app.middleware("http")
        async def hold_first_source_response(request, call_next):
            response = await call_next(request)
            if request.url.path != "/board/jobs":
                return response
            board_requests.append(request.url.path)
            if len(board_requests) == 2:

                async def replacement_body():
                    replacement_entered.set()
                    deadline = time.monotonic() + 25
                    while not replacement_release.is_set() and time.monotonic() < deadline:
                        yield b" "
                        await asyncio.sleep(.1)
                    async for chunk in response.body_iterator:
                        yield chunk

                return StreamingResponse(replacement_body(), media_type="application/json")
            if len(board_requests) > 2:
                raise AssertionError("Recovery issued an unexpected additional source request")
            if len(board_requests) != 1:
                return response

            async def interrupted_body():
                entered.set()
                # Real socket reads remain active while the test identifies the
                # owned horse. Whitespace is legal JSON; the payload is withheld.
                deadline = time.monotonic() + 25
                while not release.is_set() and time.monotonic() < deadline:
                    yield b" "
                    await asyncio.sleep(.1)
                async for chunk in response.body_iterator:
                    yield chunk

            return StreamingResponse(interrupted_body(), media_type="application/json")

        with patch("fixtures.mock_server.create_mock_app", return_value=app), fixture_server() as origin:
            with self.client(self.store, origin) as client:
                identifier, payload = self.admit(client)
                self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 1)
                job = Job.fetch(identifier, connection=self.redis)
                self.assertEqual(job.func_name, "workers.tasks.execute_operation")
                self.assertEqual(job.args, (identifier,))
                with self.worker(origin, "first") as first:
                    until(entered.is_set, "Production workhorse never reached the loopback source",
                          seconds=self.WORKER_ADMISSION_SECONDS)
                    execution = until(lambda: first.capture_horse(job), "Workhorse identity was not established",
                                      seconds=self.WORKER_ADMISSION_SECONDS)
                    original = self.read(identifier)
                    self.assertEqual((original["state"], original["attempt_count"]), ("RUNNING", 1))
                    first_binding = workhorse_fixture.rq_job_binding(job, [execution])
                    self.assertEqual(first_binding["job_id"], identifier)
                    self.assertIsNotNone(first_binding["created_at"])
                    self.assertIsNotNone(first_binding["enqueued_at"])
                    self.assertEqual(first_binding["worker_name"], first.worker.name)
                    self.assertEqual(first_binding["executions"][0]["id"], execution.id)
                    self.assertEqual(first_binding["executions"][0]["job_id"], identifier)
                    self.assertEqual(first_binding["executions"][0]["worker_name"], first.worker.name)
                    self.assertEqual(first_binding["status"], "started")
                    first_lease_expires_at = datetime.fromisoformat(original["lease_expires_at"])
                    self.assertGreater(first_lease_expires_at.timestamp(), time.time())
                    self.assertEqual(job.args, (identifier,))
                    self.assertEqual(job.func_name, "workers.tasks.execute_operation")
                    self.assertEqual(job.origin, "mjobs-discovery")
                    execution_receipt.append({
                        "operation_id": identifier,
                        "attempt": 1,
                        "lease_expires_at": original["lease_expires_at"],
                        "queue": first.queue,
                        "worker": {
                            "name": first.worker.name,
                            "pid": first.identity.pid,
                            "started": first.identity.started,
                            "group": first.identity.group,
                            "session": first.identity.session,
                        },
                        "rq": first_binding,
                    })
                    self.capture_execution(identifier, execution)
                    registry_score = self.redis.zscore(self.queue.started_job_registry.key, execution.composite_key)
                    self.assertIsNotNone(registry_score)
                    self.assertLessEqual(registry_score, time.time() + 95, "RQ expiry exceeds the bounded fixture window")
                    # A second actual worker must not turn a live started job
                    # into a second delivery, claim or source request.
                    with self.worker(origin, "live-control") as live:
                        until(live.registered, "Live-owner control worker did not register",
                              seconds=self.WORKER_ADMISSION_SECONDS)
                        # Never SIGKILL this worker while RQ's 899s queue
                        # maintenance lock can be held during startup cleanup.
                        until(live.idle_after_startup_maintenance,
                              "Live-owner control worker did not finish startup maintenance",
                              seconds=self.WORKER_ADMISSION_SECONDS)
                        self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 0)
                        self.assertEqual(self.read(identifier)["attempt_count"], 1)
                        self.assertEqual(job.get_status(refresh=True), "started")
                        self.assertEqual(len(board_requests), 1)
                    first.abandon()
                    self.assertEqual(first.process.returncode, -signal.SIGKILL)
                    self.assertEqual(job.get_status(refresh=True), "started")
                    self.assertEqual(self.read(identifier)["state"], "RUNNING")
                    release.set()

                    # Natural SQL expiry alone is insufficient: the real
                    # started registry still owns delivery until maintenance.
                    lease = datetime.fromisoformat(original["lease_expires_at"]).timestamp()
                    until(lambda: time.time() > lease + .2, "SQL lease did not expire", seconds=70)
                    self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 0)
                    self.assertEqual(self.read(identifier)["state"], "QUEUED")
                    self.assertEqual(job.get_status(refresh=True), "started")
                    self.assertLess(time.time(), registry_score, "Fixture lost the SQL/RQ expiry gap")
                    until(lambda: time.time() > registry_score + 1,
                          "RQ execution did not naturally expire", seconds=65)

                    with self.worker(origin, "replacement") as replacement:
                        until(replacement.registered, "Replacement worker never registered",
                              seconds=self.WORKER_ADMISSION_SECONDS)

                        def capture_replacement_execution(deadline):
                            try:
                                while time.monotonic() < deadline:
                                    if replacement_entered.is_set():
                                        replacement_execution = replacement.capture_horse(job)
                                        if replacement_execution is not None:
                                            break
                                    time.sleep(min(.05, max(0, deadline - time.monotonic())))
                                else:
                                    raise AssertionError(
                                        "Replacement execution identity was not established before the natural deadline"
                                    )

                                replacement_operation = self.read(identifier)
                                self.assertEqual(replacement_execution.job_id, identifier)
                                self.assertEqual(job.id, identifier)
                                self.assertEqual(job.func_name, "workers.tasks.execute_operation")
                                self.assertEqual(job.args, (identifier,))
                                self.assertEqual(job.origin, "mjobs-discovery")
                                self.assertEqual(replacement_operation["id"], identifier)
                                self.assertEqual(
                                    (replacement_operation["state"], replacement_operation["attempt_count"]),
                                    ("RUNNING", 2),
                                )
                                replacement_lease_expires_at = datetime.fromisoformat(
                                    replacement_operation["lease_expires_at"]
                                )
                                self.assertGreater(replacement_lease_expires_at.timestamp(), time.time())
                                replacement_binding = workhorse_fixture.rq_job_binding(
                                    job, [replacement_execution]
                                )
                                self.assertEqual(replacement_binding["job_id"], identifier)
                                self.assertEqual(replacement_binding["worker_name"], replacement.worker.name)
                                self.assertEqual(
                                    replacement_binding["executions"][0]["id"], replacement_execution.id
                                )
                                self.assertEqual(
                                    replacement_binding["executions"][0]["job_id"], identifier
                                )
                                self.assertEqual(
                                    replacement_binding["executions"][0]["worker_name"],
                                    replacement.worker.name,
                                )
                                self.assertEqual(replacement_binding["status"], "started")
                                self.assertIsNotNone(replacement_binding["created_at"])
                                self.assertIsNotNone(replacement_binding["enqueued_at"])
                                self.assertNotEqual(replacement_execution.id, execution.id)
                                self.assertNotEqual(replacement.worker.name, first.worker.name)
                                execution_receipt.append({
                                    "operation_id": identifier,
                                    "attempt": 2,
                                    "lease_expires_at": replacement_operation["lease_expires_at"],
                                    "queue": replacement.queue,
                                    "worker": {
                                        "name": replacement.worker.name,
                                        "pid": replacement.identity.pid,
                                        "started": replacement.identity.started,
                                        "group": replacement.identity.group,
                                        "session": replacement.identity.session,
                                    },
                                    "rq": replacement_binding,
                                })
                                self.capture_execution(identifier, replacement_execution)
                            finally:
                                replacement_release.set()

                        try:
                            self.await_recovery(
                                identifier, job, "COMPLETED",
                                on_abandoned=capture_replacement_execution,
                            )
                        finally:
                            replacement_release.set()
                        job.refresh()
                        self.assertNotEqual(first.worker.name, replacement.worker.name)
                        self.assertEqual(job.worker_name, replacement.worker.name)
                        self.assertEqual(self.read(identifier)["attempt_count"], 2)
                        self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 0)
                    self.assertEqual(len(execution_receipt), 2)
                    self.assertEqual([item["attempt"] for item in execution_receipt], [1, 2])
                    self.assertEqual({item["operation_id"] for item in execution_receipt}, {identifier})
                    self.assertEqual({item["queue"] for item in execution_receipt}, {"mjobs-discovery"})
                    self.assertEqual(
                        {item["rq"]["executions"][0]["id"] for item in execution_receipt},
                        self.captured_executions[identifier],
                    )
                    self.assertEqual(
                        {item["worker"]["name"] for item in execution_receipt},
                        {first.worker.name, replacement.worker.name},
                    )
                    # This persisted child log distinguishes registry
                    # maintenance from ordinary queue delivery/parent handling.
                    lines = replacement.log_path.read_text().splitlines()
                    self.assertTrue(any(identifier in line and "AbandonedJobError" in line for line in lines))

                reopened = Store(self.store.url)
                try:
                    with self.client(reopened, origin) as fresh:
                        final = fresh.get(f"/operations/{identifier}").json()
                        self.assertEqual((final["state"], final["attempt_count"]), ("COMPLETED", 2))
                        replay = fresh.post("/discovery", json=payload)
                        self.assertEqual(replay.status_code, 202, replay.text)
                        self.assertEqual(replay.json()["operation_id"], identifier)
                        self.assertEqual(replay.json()["state"], "COMPLETED")
                    self.assertEqual(reopened.count("worker_operations"), 1)
                    self.assertEqual(len(reopened.jobs(payload["profile_id"])), 2)
                    self.assertEqual(len(board_requests), 2)
                    with reopened.engine.connect() as connection:
                        effects = connection.execute(select(m.audit.c.id).where(
                            m.audit.c.action == "JOB_DISCOVERED")).all()
                    self.assertEqual(len(effects), 2, "One durable discovery effect per fixture job")
                    self.assertEqual(self.queue.get_job_ids(), [])
                    self.assertEqual(self.queue.started_job_registry.get_job_ids(cleanup=False), [])
                finally:
                    reopened.engine.dispose()

    @pytest.mark.usefixtures("browser_timeout_receipt")
    def test_frozen_mock_browser_timeout_reaps_captured_descendants(self):
        self._run_mock_timeout_case(fault="browser")

    @pytest.mark.usefixtures("browser_timeout_receipt")
    def test_frozen_workhorse_timeout_reaps_captured_browser_descendants(self):
        self._run_mock_timeout_case(fault="horse")

    def _run_mock_timeout_case(self, *, fault):
        hard_monitor = fault == "horse"
        receipt_name = "rq_hard_monitor_receipt" if hard_monitor else "rq_browser_timeout_receipt"
        entered, shutdown = threading.Event(), threading.Event()
        freeze_done, acknowledged = threading.Event(), threading.Event()
        browser_ready, response_completed = threading.Event(), threading.Event()
        ready_path = f"/_test/rq-horse-ready/{uuid4().hex}" if hard_monitor else None
        self.addCleanup(shutdown.set)
        gate_lock = threading.Lock()
        gate = {"state": "WAITING", "active": False, "held_at": None,
                "deadline": None, "acknowledged_at": None,
                "browser_ready_at": None, "browser_ready_count": 0, "response_completed_at": None}
        app = create_mock_app()

        def record(receipt, name=None):
            name = name or receipt_name
            encoded = json.dumps(receipt, sort_keys=True)
            prefix = "RQ_HARD_MONITOR_RECEIPT " if hard_monitor else "RQ_BROWSER_TIMEOUT_RECEIPT "
            print(prefix + encoded, flush=True)
            recorder = getattr(self, "record_browser_timeout_receipt", None)
            if recorder is not None:
                recorder(name, encoded)
            return encoded

        def gate_snapshot():
            with gate_lock:
                held = gate["held_at"]
                result = {"state": gate["state"], "stream_active": gate["active"], "limit_seconds": 10,
                          "elapsed_seconds": round(time.monotonic() - held, 3) if held is not None else None,
                          "acknowledged": acknowledged.is_set()}
                if hard_monitor:
                    result.update(browser_ready=browser_ready.is_set(),
                                  browser_ready_count=gate["browser_ready_count"],
                                  server_response_completed=response_completed.is_set())
                return result

        if hard_monitor:
            @app.get(ready_path)
            async def document_ready():
                # Only the inline script in this test's owned document receives
                # the fresh path. The test driver never requests it directly.
                with gate_lock:
                    now = time.monotonic()
                    if gate["state"] != "HELD" or not gate["active"] or now >= gate["deadline"]:
                        return Response(status_code=409)
                    gate["browser_ready_count"] += 1
                    gate["browser_ready_at"] = now
                    browser_ready.set()
                return Response(status_code=204)

        def complete_held_response():
            with gate_lock:
                now = time.monotonic()
                if shutdown.is_set() or gate["state"] != "RELEASED":
                    gate["state"] = "ABORTED"
                elif now >= gate["deadline"]:
                    gate["state"] = "EXPIRED"
                else:
                    gate["response_completed_at"] = now
                    response_completed.set()

        @app.middleware("http")
        async def hold_browser_navigation(request, call_next):
            response = await call_next(request)
            if (request.method != "GET" or not request.url.path.startswith("/ats/")
                    or request.headers.get("sec-fetch-dest") != "document"
                    or response.status_code != 200):
                return response

            if hard_monitor:
                request.scope["mjobs_test_response_completed"] = complete_held_response

            async def held_document():
                with gate_lock:
                    if gate["state"] != "WAITING":
                        gate["state"] = "AMBIGUOUS"
                        return
                    held_at = time.monotonic()
                    gate.update(state="HELD", active=True, held_at=held_at, deadline=held_at + 10)
                    entered.set()
                try:
                    if hard_monitor:
                        yield ("<!doctype html><script>fetch(" + json.dumps(ready_path)
                               + ", {cache: 'no-store', credentials: 'omit'});</script>").encode()
                    while True:
                        with gate_lock:
                            now = time.monotonic()
                            if gate["state"] == "HELD":
                                if shutdown.is_set():
                                    gate["state"] = "ABORTED"
                                elif now >= gate["deadline"]:
                                    gate["state"] = "EXPIRED"
                                elif freeze_done.is_set() and not acknowledged.is_set():
                                    gate["acknowledged_at"] = now
                                    acknowledged.set()
                            state = gate["state"]
                        if state == "RELEASED":
                            break
                        if state != "HELD":
                            return  # Expiry/abort never forwards the real document.
                        yield b" "
                        await asyncio.sleep(.1)
                    async for chunk in response.body_iterator:
                        yield chunk
                finally:
                    with gate_lock:
                        if gate["state"] == "HELD":
                            gate["state"] = "ABORTED"
                        gate["active"] = False

            return StreamingResponse(held_document(), media_type="text/html")

        server = SimpleNamespace(Server=uvicorn.Server, Config=partial(
            uvicorn.Config, http=MockResponseCompletionProtocol if hard_monitor else "auto"))
        with (patch("fixtures.mock_server.uvicorn", server),
              patch("fixtures.mock_server.create_mock_app", return_value=app), fixture_server() as origin):
            self.store.save_profile(dict(PROFILE))
            discover(self.store, origin, PROFILE["id"])
            verify_discovered_jobs(self.store)
            application = prepare(self.store, self.store.jobs(PROFILE["id"])[0]["id"],
                                  PROFILE["id"], self.root)
            record_mock_slot_reviews(self.store, application, origin)
            endpoint = f"/profiles/{PROFILE['id']}/applications/{application}/mock-run"
            # Dispatch reads this process's environment; the worker's own 30s
            # environment alone does not set the enqueued RQ Job.timeout.
            with self.client(self.store, origin) as client, patch.dict(
                    os.environ, {"MJOBS_OPERATION_TIMEOUT": "30"}):
                response = client.post(endpoint, json={"submit": False, "request_id": uuid4().hex})
                self.assertEqual(response.status_code, 202, response.text)
                identifier = response.json()["operation_id"]
                self.operation_ids.add(identifier)
                self.assertFalse(response.json()["external_submission_enabled"])
                self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 1)
            job = Job.fetch(identifier, connection=self.redis)
            self.assertEqual((job.func_name, job.args, job.origin, job.timeout),
                             ("workers.tasks.execute_operation", (identifier,), "mjobs-application", 30))
            rq_bindings = {"queued": workhorse_fixture.rq_job_binding(job)}
            # This is an earlier bound, not RQ's internal monitor timestamp.
            # RQ sets its parent and child started_at values independently.
            worker_launch_started = time.monotonic()
            worker_label = "horse-timeout" if hard_monitor else "browser-timeout"
            with self.worker(origin, worker_label, queue="mjobs-application",
                             log_level="INFO" if hard_monitor else "WARNING") as worker:
                try:
                    try:
                        until(entered.is_set, "Production browser did not reach loopback ATS",
                              seconds=self.WORKER_ADMISSION_SECONDS)
                        with gate_lock:
                            self.assertEqual(gate["state"], "HELD", "Browser response gate unavailable")
                            gate_deadline = gate["deadline"]
                        execution = until(lambda: worker.capture_horse(job), "Browser horse not established",
                                          seconds=max(0, gate_deadline - time.monotonic()))
                        self.capture_execution(identifier, execution)
                        rq_bindings["captured"] = workhorse_fixture.rq_job_binding(job, [execution])
                        job.refresh()
                        rq_bindings["refreshed"] = workhorse_fixture.rq_job_binding(job, job.get_executions())
                        workhorse_fixture.assert_captured_rq_binding(
                            rq_bindings["queued"], rq_bindings["captured"], rq_bindings["refreshed"], 30)
                        self.assertIsNotNone(job.started_at)
                        job_started_at = job.started_at.timestamp()
                        self.assertLess(time.time() - job_started_at, 25,
                                        "Insufficient RQ budget remains to establish the browser fault")

                        if hard_monitor:
                            until(browser_ready.is_set, "Owned document JavaScript did not reach its fresh endpoint",
                                  seconds=max(0, gate_deadline - time.monotonic() - 2))

                        def before_freeze():
                            job.refresh()
                            rq_bindings["before_stop"] = workhorse_fixture.rq_job_binding(job, job.get_executions())
                            workhorse_fixture.assert_captured_rq_binding(
                                rq_bindings["queued"], rq_bindings["captured"], rq_bindings["before_stop"], 30)
                            with gate_lock:
                                self.assertEqual(gate["state"], "HELD", "Browser response no longer held")
                                self.assertTrue(gate["active"], "Browser response stream aborted")
                                if hard_monitor:
                                    self.assertTrue(browser_ready.is_set(), "Browser readiness not established")
                                    self.assertEqual(gate["browser_ready_count"], 1, "Ambiguous readiness probe")
                                # freeze_process itself is bounded by two seconds.
                                self.assertLess(time.monotonic() + 2, gate["deadline"],
                                                "Gate cannot contain the bounded browser freeze")
                                self.assertLess(time.time() + 2, job_started_at + job.timeout,
                                                "RQ deadline cannot contain the bounded browser freeze")

                        from services.applications.browser_profiles import browser_profile_path
                        profile_path = browser_profile_path(self.root / application)
                        if hard_monitor:
                            browser = worker.capture_browser(profile_path)  # Selection emits no signal.
                            worker.freeze_horse(before_freeze=before_freeze)
                        else:
                            browser = worker.freeze_browser(profile_path, before_freeze=before_freeze)
                        frozen_at = time.monotonic()
                        frozen_after_seconds = time.time() - job_started_at
                        self.assertLess(frozen_after_seconds, job.timeout, "Freeze completed after RQ deadline")
                        # Keep a nonempty immutable inventory before any ancestor
                        # exits. A later empty /proc children list proves nothing.
                        original = tuple(worker.owned.values())
                        self.assertIn(browser, original)
                        self.assertGreater(len(original), 3)  # worker, horse, driver, browser
                        fault_snapshot = None
                        if hard_monitor:
                            self.assertIn(worker.browser_driver, original)
                            fault_snapshot = {role: workhorse_fixture.process_snapshot(owned)
                                              for role, owned in (("horse", worker.horse), ("parent", worker.identity),
                                                                  ("driver", worker.browser_driver), ("browser", browser))}
                            self.assertTrue(fault_snapshot["horse"]["alive"])
                            self.assertIn(fault_snapshot["horse"]["state"], {"T", "t"})
                            self.assertTrue(all(value["alive"] and value["state"] not in {"T", "t"}
                                                for role, value in fault_snapshot.items() if role != "horse"))
                        with gate_lock:
                            self.assertEqual(gate["state"], "HELD", "Gate expired/aborted during freeze")
                            self.assertTrue(gate["active"], "Browser response stream aborted during freeze")
                            self.assertLess(frozen_at, gate["deadline"], "Freeze completed after gate expiry")
                            freeze_done.set()

                        def gate_acknowledged_or_closed():
                            with gate_lock:
                                return acknowledged.is_set() or gate["state"] != "HELD"

                        until(gate_acknowledged_or_closed, "Held response did not acknowledge the completed freeze",
                              seconds=max(0, gate_deadline - time.monotonic()))
                        with gate_lock:
                            now = time.monotonic()
                            self.assertEqual(gate["state"], "HELD", "Response gate closed before acknowledgment")
                            self.assertTrue(gate["active"] and acknowledged.is_set(), "Held-response handshake absent")
                            self.assertGreaterEqual(gate["acknowledged_at"], frozen_at)
                            self.assertLess(now, gate["deadline"], "Response gate expired before release")
                            self.assertLess(time.time() - job_started_at, job.timeout,
                                            "RQ deadline elapsed before held-response handshake")
                            gate_at_release = {"state": "HELD", "stream_active": True, "limit_seconds": 10,
                                               "freeze_after_seconds": round(frozen_at - gate["held_at"], 3),
                                               "ack_after_seconds": round(gate["acknowledged_at"] - gate["held_at"], 3),
                                               "release_after_seconds": round(now - gate["held_at"], 3)}
                            gate["state"] = "RELEASED"
                        if hard_monitor:
                            # Finish the healthy response promptly after the sole
                            # SIGSTOP. A post-STOP DOM fetch would itself require
                            # the stopped horse's route callback, so this receipt
                            # deliberately proves server response completion.
                            remaining = min(frozen_at + 2 - time.monotonic(),
                                            gate_deadline - time.monotonic(),
                                            job_started_at + job.timeout - time.time())
                            until(response_completed.is_set, "Healthy response did not complete after horse stop",
                                  seconds=max(0, remaining))
                            with gate_lock:
                                completed_at = gate["response_completed_at"]
                                self.assertEqual(gate["state"], "RELEASED")
                                self.assertLess(completed_at, gate_deadline)
                                self.assertLessEqual(completed_at - frozen_at, 2)
                                self.assertLess(time.time() - job_started_at, job.timeout)
                                gate_at_release.update(
                                    readiness_endpoint=ready_path,
                                    browser_ready_after_seconds=round(gate["browser_ready_at"] - gate["held_at"], 3),
                                    server_response_completed=True,
                                    response_completion_after_freeze_seconds=round(completed_at - frozen_at, 3))
                        self.assertEqual(worker.worker.job_monitoring_interval, 30)
                    except Exception as error:
                        record({"schema_version": 1, "operation_id": identifier,
                                "phase": "FIXTURE_ADMISSION", "qualified": False,
                                "rq_bindings": rq_bindings,
                                "error_type": type(error).__name__, "gate": gate_snapshot(),
                                "processes": [workhorse_fixture.process_snapshot(owned)
                                              for owned in worker.owned.values()],
                                "observation_before_fixture_teardown": True},
                               "rq_hard_monitor_admission" if hard_monitor else "rq_browser_timeout_admission")
                        raise

                    terminal_after_seconds = None
                    terminal_since_launch = None
                    terminal_result = None
                    stopped_horse_witness = None
                    first_runnable = None
                    first_horse_exit = None
                    observation_error = None
                    survivor_grace_started = None
                    observation_limit = job.timeout + 60 + worker.worker.job_monitoring_interval + 10

                    def outcome():
                        nonlocal terminal_after_seconds, terminal_since_launch, stopped_horse_witness, terminal_result
                        nonlocal first_runnable, first_horse_exit
                        self.assertIsNone(worker.process.poll(), "Production RQ monitor exited")
                        status = job.get_status(refresh=True)
                        horse = workhorse_fixture.process_snapshot(worker.horse)
                        if hard_monitor:
                            first_runnable, first_horse_exit = workhorse_fixture.observe_hard_monitor_transition(
                                horse, time.monotonic(), worker_launch_started + job.timeout + 60,
                                stopped_horse_witness is not None, first_runnable, first_horse_exit,
                            )
                            if horse["alive"] and horse["state"] in {"T", "t"}:
                                if time.time() - job_started_at >= job.timeout + 1 and stopped_horse_witness is None:
                                    stopped_horse_witness = {
                                        "after_job_start_seconds": round(time.time() - job_started_at, 3),
                                        "after_prelaunch_seconds": round(time.monotonic() - worker_launch_started, 3),
                                        "rq_status": status, "horse": horse,
                                        "companions": {role: workhorse_fixture.process_snapshot(owned)
                                                       for role, owned in (("parent", worker.identity),
                                                                           ("driver", worker.browser_driver),
                                                                           ("browser", browser))}}
                                    self.assertEqual(status, "started", "RQ left started before the stopped-horse witness")
                                    self.assertTrue(all(value["alive"] and value["state"] not in {"T", "t"}
                                                        for value in stopped_horse_witness["companions"].values()),
                                                    "A companion exited/stopped before the past-soft-deadline witness")
                            self.assertNotEqual(status, "finished", "A finished job cannot qualify hard monitor recovery")
                            settled = status == "failed" and not horse["alive"]
                        else:
                            settled = status in {"finished", "failed"} and not horse["alive"]
                        if settled:
                            terminal_result = workhorse_fixture.result_for_execution(job, execution)
                        if settled and terminal_result is not None:
                            terminal_after_seconds = time.time() - job_started_at
                            terminal_since_launch = time.monotonic() - worker_launch_started
                            return True
                        # Observe only the identities captured before the fault.
                        # Acquiring new ownership during shutdown can race exits.
                        return False

                    try:
                        # RQ 2.12: timeout+60, checked at the next 30s monitor
                        # interval. The 130s allowance starts at the original job
                        # start, not at fault injection. Teardown never helps it.
                        remaining = observation_limit - (time.time() - job_started_at)
                        until(outcome, "Production timeout did not settle the original RQ horse",
                              seconds=max(0, remaining))
                        survivor_grace_started = time.monotonic()
                        until(lambda: not any(workhorse_fixture.running(owned)
                                              for owned in original
                                              if owned.pid != worker.identity.pid),
                              "Captured processes survived the production timeout", seconds=5)
                    except (AssertionError, RuntimeError) as error:
                        # Preserve the first observation before the final oracle
                        # raises or OwnedWorker performs any containment cleanup.
                        observation_error = str(error)
                    finally:
                        row = self.read(identifier)
                        elapsed = time.time() - job_started_at
                        exception = (terminal_result.exc_string or "") if terminal_result is not None else ""
                        if hard_monitor:
                            monitor_kill_logged = worker.monitor_kill_logged()
                            monitor_compatible = (
                                job.get_status(refresh=True) == "failed"
                                and terminal_result is not None and terminal_result.type == Result.Type.FAILED
                                and "Work-horse terminated unexpectedly" in exception
                                and monitor_kill_logged
                                and stopped_horse_witness is not None
                                and terminal_since_launch is not None
                                and terminal_since_launch >= job.timeout + 60)
                            mechanism = "rq-hard-monitor-window-compatible" if monitor_compatible else "unclassified-failure"
                        else:
                            mechanism = workhorse_fixture.frozen_browser_timeout_mechanism(
                                row["error"], exception, terminal_after_seconds, job.timeout,
                            )
                        receipt = {
                            "schema_version": 1, "operation_id": identifier, "phase": "PRODUCTION_TIMEOUT",
                            "rq_status": job.get_status(refresh=True), "rq_timeout_seconds": job.timeout,
                            "rq_bindings": rq_bindings,
                            "original_result": terminal_result.type.name if terminal_result is not None else None,
                            "frozen_after_seconds": round(frozen_after_seconds, 3), "gate_at_release": gate_at_release,
                            "observed_after_seconds": round(elapsed, 3), "observation_limit_seconds": observation_limit,
                            "terminal_after_seconds": (round(terminal_after_seconds, 3)
                                                       if terminal_after_seconds is not None else None),
                            "survivor_grace_limit_seconds": 5,
                            "survivor_grace_elapsed_seconds": (round(time.monotonic() - survivor_grace_started, 3)
                                                               if survivor_grace_started is not None else None),
                            "mechanism": mechanism, "observation_error": observation_error,
                            "sql": {key: row[key] for key in ("state", "error", "attempt_count")},
                            "worker_pid": worker.identity.pid, "horse_pid": worker.horse.pid,
                            "browser_pid": browser.pid, "initial_identity_count": len(original),
                            "observation_scope": "captured-original-identities",
                            "processes": [workhorse_fixture.process_snapshot(owned)
                                          for owned in original],
                            "observation_before_fixture_teardown": True,
                        }
                        if hard_monitor:
                            receipt.update(
                                fault="original-workhorse-only-SIGSTOP", fault_snapshot=fault_snapshot,
                                stopped_horse_witness=stopped_horse_witness,
                                terminal_since_prelaunch_seconds=(round(terminal_since_launch, 3)
                                                                 if terminal_since_launch is not None else None),
                                conservative_prelaunch_lower_bound_seconds=job.timeout + 60,
                                monitor_start_timestamp_observed=False,
                                worker_kill_logged=monitor_kill_logged,
                                first_runnable_since_prelaunch_seconds=(round(first_runnable - worker_launch_started, 3)
                                                                        if first_runnable is not None else None),
                                first_horse_exit_since_prelaunch_seconds=(round(first_horse_exit - worker_launch_started, 3)
                                                                          if first_horse_exit is not None else None),
                                unexpected_horse_failure_marker="Work-horse terminated unexpectedly" in exception,
                                sql_role="diagnostic-only")
                        encoded = record(receipt)
                    self.assertIsNone(observation_error, encoded)
                    self.assertIsNotNone(terminal_after_seconds, encoded)
                    self.assertLessEqual(terminal_after_seconds, observation_limit, encoded)
                    self.assertNotEqual(mechanism, "unclassified-failure", encoded)
                    if hard_monitor:
                        self.assertIsNotNone(stopped_horse_witness, encoded)
                        self.assertEqual(receipt["rq_status"], "failed", encoded)
                        self.assertTrue(receipt["worker_kill_logged"], encoded)
                        self.assertTrue(receipt["unexpected_horse_failure_marker"], encoded)
                        self.assertGreaterEqual(terminal_since_launch, job.timeout + 60, encoded)
                        parent = next(value for value in receipt["processes"] if value["pid"] == worker.identity.pid)
                        self.assertTrue(parent["alive"] and parent["state"] not in {"T", "t"}, encoded)
                        self.assertIsNone(worker.process.poll(), encoded)
                    else:
                        self.assertEqual(mechanism, "rq-timeout-exception", encoded)
                        self.assertIn(row["state"], {"FAILED", "BLOCKED", "DEAD_LETTERED"}, encoded)
                        self.assertEqual(row["attempt_count"], 1, encoded)
                    self.assertEqual(httpx.get(origin + "/_test/request-counts", timeout=3,
                                               trust_env=False).json(), {"review": 0, "submit": 0})
                finally:
                    shutdown.set()

    def test_abandoned_mock_submit_with_unavailable_receipt_remains_uncertain_without_resubmission(self):
        accepted, release, receipt_outage = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        receipt_reads = []
        receipt_file = self.root / "synthetic-receipts.json"
        app = create_mock_app(receipt_file)

        @app.middleware("http")
        async def interrupt_accepted_submission(request, call_next):
            if receipt_outage.is_set() and request.url.path.startswith("/ats/receipts/"):
                receipt_reads.append(request.url.path)
                return Response(status_code=503, content=b"synthetic receipt outage")
            response = await call_next(request)
            if request.method != "POST" or not request.url.path.startswith("/ats/submit/"):
                return response
            self.assertEqual(response.status_code, 200)
            # The actual fixture handler has persisted one receipt; the browser
            # has not received the confirmation. No production hook is patched.
            accepted.set()

            async def withheld_confirmation():
                deadline = time.monotonic() + 25
                while not release.is_set() and time.monotonic() < deadline:
                    yield b" "
                    await asyncio.sleep(.1)
                async for chunk in response.body_iterator:
                    yield chunk

            return StreamingResponse(withheld_confirmation(), media_type="text/html")

        with patch("fixtures.mock_server.create_mock_app", return_value=app), fixture_server() as origin:
            # Controlled setup only. The operation under test is admitted by the
            # public mock-run API and executed solely by real RQ workhorses.
            self.store.save_profile(dict(PROFILE))
            discover(self.store, origin, PROFILE["id"])
            verify_discovered_jobs(self.store)
            application = prepare(self.store, self.store.jobs(PROFILE["id"])[0]["id"],
                                  PROFILE["id"], self.root)
            record_mock_slot_reviews(self.store, application, origin)
            endpoint = f"/profiles/{PROFILE['id']}/applications/{application}"
            request_id = uuid4().hex
            with self.client(self.store, origin) as client:
                queued = client.post(endpoint + "/mock-run", json={"submit": True, "request_id": request_id})
                self.assertEqual(queued.status_code, 202, queued.text)
                identifier = queued.json()["operation_id"]
                self.operation_ids.add(identifier)
                self.assertFalse(queued.json()["external_submission_enabled"])
                self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 1)
                job = Job.fetch(identifier, connection=self.redis)
                self.assertEqual(job.origin, "mjobs-application")
                self.assertEqual(job.func_name, "workers.tasks.execute_operation")
                self.assertEqual(job.args, (identifier,))
                with self.worker(origin, "submit-first", queue="mjobs-application") as first:
                    until(accepted.is_set, "Real fixture browser never submitted to the loopback ATS",
                          seconds=self.WORKER_ADMISSION_SECONDS)
                    execution = until(lambda: first.capture_horse(job), "Submission horse identity not established",
                                      seconds=self.WORKER_ADMISSION_SECONDS)
                    self.capture_execution(identifier, execution)
                    receipts = json.loads(receipt_file.read_text())
                    self.assertEqual(receipts[application]["submission_count"], 1)
                    self.assertEqual(self.store.application(application)["state"], "SUBMITTING")
                    original = self.read(identifier)
                    self.assertEqual((original["state"], original["attempt_count"]), ("RUNNING", 1))
                    attempts = read_attempt_history(self.store, PROFILE["id"], application)
                    self.assertEqual(len(attempts["attempts"]), 1)
                    score = self.redis.zscore(job.started_job_registry.key, execution.composite_key)
                    self.assertIsNotNone(score)
                    self.assertLessEqual(score, time.time() + 95)
                    first.abandon()
                    self.assertEqual(first.process.returncode, -signal.SIGKILL)
                    self.assertEqual(job.get_status(refresh=True), "started")
                    receipt_outage.set()
                    release.set()
                    # No SQL lease edits or fabricated Redis timestamps. The
                    # replacement performs its own outbox and RQ maintenance.
                    lease = datetime.fromisoformat(original["lease_expires_at"]).timestamp()
                    until(lambda: time.time() > max(lease, score) + 1,
                          "Submission execution did not naturally expire", seconds=100)
                    with self.worker(origin, "submit-replacement", queue="mjobs-application") as replacement:
                        until(replacement.registered, "Submission replacement worker did not register",
                              seconds=self.WORKER_ADMISSION_SECONDS)

                        def capture_replacement_execution(deadline):
                            replacement_execution = until(
                                lambda: replacement.capture_horse(job),
                                "Submission replacement execution identity was not established",
                                seconds=max(0, deadline - time.monotonic()),
                            )
                            self.assertNotEqual(replacement_execution.id, execution.id)
                            self.capture_execution(identifier, replacement_execution)

                        self.await_recovery(identifier, job, "BLOCKED",
                                            on_abandoned=capture_replacement_execution)
                        job.refresh()
                        self.assertEqual(job.worker_name, replacement.worker.name)
                        self.assertNotEqual(first.worker.name, replacement.worker.name)
                        self.assertEqual(self.read(identifier)["attempt_count"], 2)
                        self.assertEqual(dispatch_pending(self.store, self.redis_url)["count"], 0)
                        self.assertEqual(len(self.captured_executions[identifier]), 2)
                    self.assertTrue(any(identifier in line and "AbandonedJobError" in line
                                        for line in replacement.log_path.read_text().splitlines()))

                reopened = Store(self.store.url)
                try:
                    with self.client(reopened, origin) as fresh:
                        operation = fresh.get(f"/operations/{identifier}").json()
                        self.assertEqual((operation["state"], operation["error"]),
                                         ("BLOCKED", "SUBMISSION_UNCONFIRMED"))
                        saved = fresh.get(endpoint).json()
                        self.assertEqual(saved["state"], "SUBMISSION_UNCONFIRMED")
                        self.assertEqual(len(saved["attempts"]), 1)
                        self.assertEqual(read_attempt_history(reopened, PROFILE["id"], application), attempts)
                        replay = fresh.post(endpoint + "/mock-run", json={"submit": True, "request_id": request_id})
                        self.assertEqual(replay.status_code, 202, replay.text)
                        self.assertEqual(replay.json()["operation_id"], identifier)
                        refused = fresh.post(endpoint + "/mock-run", json={"submit": True, "request_id": uuid4().hex})
                        self.assertEqual(refused.status_code, 409, refused.text)
                        self.assertEqual(refused.json()["detail"]["code"], "RECONCILIATION_REQUIRED")
                    self.assertTrue(receipt_reads, "Replacement must try the real receipt endpoint")
                    self.assertEqual(json.loads(receipt_file.read_text()), receipts)
                    self.assertEqual(httpx.get(origin + "/_test/request-counts", timeout=3,
                                               trust_env=False).json(), {"review": 1, "submit": 1})
                    self.assertEqual(read_attempt_history(reopened, PROFILE["id"], application), attempts)
                    self.assertEqual(reopened.count("worker_operations"), 1)
                finally:
                    reopened.engine.dispose()
