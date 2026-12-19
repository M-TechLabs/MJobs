"""MJ-REF-033 (#403): RQ timeout signal mapping for blocked DISCOVER search.

The opt-in path uses only disposable loopback Redis and a synthetic adapter;
it never contacts a source or performs an application action.
"""
from threading import Event
import importlib
import os
import sys
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from rq.job import Job
from rq.results import Result

from services.applications.provider_registry import ApplicationAdapterRegistry
from services.discovery.sources.contract import CollectionStrategy, SourceCapability, SourceCapabilities
from services.discovery.sources.registry import SourceAdapterRegistry
from tests.integration.test_spine import PROFILE
from workers.dispatch import dispatch_pending, enqueue_operation


_NEVER_RELEASE = Event()


class _SynchronousBlockingAdapter:
    def __init__(self, **_kwargs):
        pass

    def capabilities(self):
        return SourceCapabilities(CollectionStrategy.API, frozenset({SourceCapability.DISCOVERY}))

    def search(self):
        # This models a handler that never returns to the cooperative check.
        _NEVER_RELEASE.wait()


SOURCE_ADAPTER_REGISTRY = SourceAdapterRegistry([
    ("deadline_fixture", lambda _source, **kwargs: _SynchronousBlockingAdapter(**kwargs)),
])
APPLICATION_ADAPTER_REGISTRY = ApplicationAdapterRegistry([
    ("deadline_fixture", lambda: object()),
])


@unittest.skipUnless(sys.platform == "linux", "NOT_RUN: real forking RQ worker requires Linux")
@unittest.skipUnless(os.environ.get("MJOBS_REDIS_URL"), "NOT_RUN: explicit disposable CI Redis absent")
class TestDiscoverWorkhorseDeadline(unittest.TestCase):
    def test_rq_timeout_signal_maps_to_durable_discover_failure(self):
        # Reuse the established opt-in Redis, process ownership, and natural
        # cleanup contract without importing its unrelated test cases at collection.
        recovery = importlib.import_module("tests.integration.test_rq_workhorse_recovery")
        case = recovery.RqWorkhorseRecoveryTests("runTest")
        case.setUp()
        try:
            profile_id = "rq-deadline-" + uuid4().hex
            case.store.save_profile({**PROFILE, "id": profile_id})
            from services.discovery.sources.collect import configure_source

            source_id = configure_source(
                case.store, "blocked-synthetic", provider="deadline_fixture",
                jitter_seconds=0, registry=SOURCE_ADAPTER_REGISTRY,
            )
            identifier = enqueue_operation(case.store, "DISCOVER", profile_id,
                                            {"source_id": source_id})
            case.operation_ids.add(identifier)

            with patch.dict(os.environ, {"MJOBS_OPERATION_TIMEOUT": "30"}):
                self.assertEqual(
                    dispatch_pending(case.store, case.redis_url, registry_module=__name__)["count"], 1,
                )
            job = Job.fetch(identifier, connection=case.redis)
            self.assertEqual((job.func_name, job.args, job.origin, job.timeout),
                             ("workers.tasks.execute_operation", (identifier,), "mjobs-discovery", 30))
            queued_binding = recovery.workhorse_fixture.rq_job_binding(job)

            with case.worker("http://127.0.0.1:1", "discover-hard-deadline") as worker:
                # Current main claims DISCOVER as RUNNING/PREPARING, then records
                # FETCHING_POSTINGS (workers/tasks.py, record_running_operation_progress)
                # before invoking the collector, so a handler blocked in search()
                # persists FETCHING_POSTINGS, not PREPARING. The archived predicate
                # required PREPARING and only matched a transient window.
                def persisted_claim():
                    row = case.read(identifier)
                    if (row["id"] == identifier and row["kind"] == "DISCOVER"
                            and row["entity_id"] == profile_id and row["state"] == "RUNNING"
                            and row["attempt_count"] == 1 and row["current_step"] == "FETCHING_POSTINGS"
                            and row["lease_expires_at"]):
                        return row
                    return None

                claim = recovery.until(
                    persisted_claim, "Exact DISCOVER claim was not persisted", seconds=10,
                )
                self.assertEqual((claim["id"], claim["kind"], claim["entity_id"],
                                  claim["state"], claim["attempt_count"], claim["current_step"]),
                                 (identifier, "DISCOVER", profile_id, "RUNNING", 1, "FETCHING_POSTINGS"))
                execution = recovery.until(lambda: worker.capture_horse(job),
                                            "DISCOVER workhorse was not captured")
                case.capture_execution(identifier, execution)
                captured_binding = recovery.workhorse_fixture.rq_job_binding(job, [execution])
                job.refresh()
                refreshed_binding = recovery.workhorse_fixture.rq_job_binding(job, job.get_executions())
                recovery.workhorse_fixture.assert_captured_rq_binding(
                    queued_binding, captured_binding, refreshed_binding, 30,
                )
                job_started_at = job.started_at.timestamp()

                # Measure RQ's alarm from its execution start. The cooperative
                # monotonic operation deadline starts later in execute_operation
                # and is not inferred from Job.started_at.
                observation_limit = job.timeout + 60 + worker.worker.job_monitoring_interval + 10

                def completed_result():
                    if job.get_status(refresh=True) != "finished":
                        return None
                    return recovery.workhorse_fixture.result_for_execution(job, execution)

                result = recovery.until(
                    completed_result, "RQ did not naturally settle blocked DISCOVER",
                    seconds=max(0, observation_limit - (time.time() - job_started_at)),
                )
                observed_seconds = time.time() - job_started_at
                self.assertGreaterEqual(observed_seconds, job.timeout - 2)
                self.assertLessEqual(observed_seconds, observation_limit)
                self.assertEqual(result.type, Result.Type.SUCCESSFUL)
                self.assertIsNone(result.exc_string)
                # RQ 2.12 commits the finished result before perform_job
                # returns to main_work_horse, which then calls os._exit(0).
                # Wait for the natural exit instead of racing that commit.
                recovery.until(
                    lambda: not recovery.workhorse_fixture.running(worker.horse),
                    "DISCOVER workhorse did not exit within 5s after result", seconds=5,
                )
                self.assertEqual(result.return_value, {
                    "operation_id": identifier,
                    "status": "DEAD_LETTERED",
                    "error_category": "SourceCollectionBoundaryError",
                    "failure": {"code": "SourceCollectionBoundaryError",
                                "category": None},
                })
                terminal = case.read(identifier)
                self.assertEqual((terminal["state"], terminal["error"], terminal["attempt_count"]),
                                 ("DEAD_LETTERED", "SourceCollectionBoundaryError", 1))
                self.assertEqual(case.store.jobs(profile_id), [])

            # Wait for natural RQ reference expiry; cleanup never prunes a live
            # execution or started-registry entry.
            grace = recovery.workhorse_fixture.redelivery_seconds(case.redis, job)
            recovery.until(lambda: case.redis.pttl(job.execution_registry.key) == -2,
                           "Owned RQ execution reference did not expire naturally", seconds=grace)
        finally:
            case.doCleanups()
