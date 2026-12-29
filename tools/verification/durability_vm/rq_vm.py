"""Use the issue's production workhorse fixture across a named guest power cut."""
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch

from tests.integration import test_rq_workhorse_recovery as t


def run(mode):
    if not __debug__ or os.getenv("MJOBS_VM_008_REDIS_RESTART") != "durability008":
        raise SystemExit("Explicit disposable guest opt-in required")
    if Path("/etc/hostname").read_text().strip() != "durability008":
        raise SystemExit("Wrong guest")
    case = t.RqWorkhorseRecoveryTests()
    case.redis_url = t.admit_redis("redis://127.0.0.1:6379/8")
    case.redis = t.Redis.from_url(case.redis_url)
    case.root = Path.cwd() / "rq008"
    if mode == "first":
        assert case.redis.dbsize() == 0
        case.root.mkdir()
    case.store = t.Store(f"sqlite:///{case.root / 'operation.db'}")
    case.workers, case.operation_ids, case.captured_executions = [], set(), {}
    case.queue = t.Queue("mjobs-discovery", connection=case.redis)
    receipt = case.root / "attempt.json"
    app = t.create_mock_app()
    entered = threading.Event()
    calls = []

    @app.middleware("http")
    async def hold(request, call_next):
        if request.url.path == "/board/jobs":
            calls.append(1)
            entered.set()
            if mode == "first":
                await asyncio.sleep(22)
        return await call_next(request)

    with patch("fixtures.mock_server.create_mock_app", return_value=app), t.fixture_server() as origin:
        if mode == "first":
            case.store.migrate()
            case.store.bind_workspace_mode("FIXTURE")
            with case.client(case.store, origin) as client:
                identifier, payload = case.admit(client)
                assert t.dispatch_pending(case.store, case.redis_url)["count"] == 1
                job = t.Job.fetch(identifier, connection=case.redis)
                with case.worker(origin, "first") as worker:
                    assert entered.wait(90)
                    execution = t.until(lambda: worker.capture_horse(job), "horse missing")
                    row = case.read(identifier)
                    assert (row["state"], row["attempt_count"]) == ("RUNNING", 1)
                    assert job.get_status(refresh=True) == "started"
                    score = case.redis.zscore(case.queue.started_job_registry.key, execution.composite_key)
                    assert score and len(calls) == 1
                    receipt.write_text(json.dumps([identifier, payload, score, worker.worker.name,
                                                   datetime.fromisoformat(row["lease_expires_at"]).timestamp()]))
                    os.sync()
                    print("HOLD started workhorse and durable Redis AOF", flush=True)
                    time.sleep(15)
                    raise TimeoutError("missed cut")
        elif mode == "second":
            identifier, payload, score, previous, lease = json.loads(receipt.read_text())
            job = t.Job.fetch(identifier, connection=case.redis)
            assert job.get_status(refresh=True) == "started"
            assert case.read(identifier)["attempt_count"] == 1
            print("restored started job; waiting for natural expiry", flush=True)
            t.until(lambda: time.time() > lease + .2, "SQL expiry", seconds=70)
            assert t.dispatch_pending(case.store, case.redis_url)["count"] == 0
            assert case.read(identifier)["state"] == "QUEUED"
            t.until(lambda: time.time() > score + 1, "RQ expiry", seconds=100)
            with case.worker(origin, "replacement") as worker:
                t.until(worker.registered, "replacement missing", seconds=90)
                case.await_recovery(identifier, job, "COMPLETED")
                job.refresh()
                assert job.worker_name == worker.worker.name != previous
                assert case.read(identifier)["attempt_count"] == 2
                assert t.dispatch_pending(case.store, case.redis_url)["count"] == 0
            assert any(identifier in line and "AbandonedJobError" in line
                       for line in worker.log_path.read_text().splitlines())
            reopened = t.Store(case.store.url)
            with case.client(reopened, origin) as fresh:
                replay = fresh.post("/discovery", json=payload)
                assert replay.status_code == 202
                assert replay.json()["operation_id"] == identifier
                assert replay.json()["state"] == "COMPLETED"
            assert reopened.count("worker_operations") == 1
            assert len(reopened.jobs(payload["profile_id"])) == 2
            with reopened.engine.connect() as conn:
                effects = conn.execute(t.select(t.m.audit.c.id).where(
                    t.m.audit.c.action == "JOB_DISCOVERED")).all()
            assert len(effects) == 2 and len(calls) == 1
            assert not case.queue.get_job_ids()
            assert not case.queue.started_job_registry.get_job_ids(cleanup=False)
            print("AbandonedJobError; one operation, two attempts, two jobs, two effects, replay stable")
        else:
            raise ValueError(mode)


if __name__ == "__main__":
    run(sys.argv[1])
