"""Fresh runtime signals for the local dependency readiness endpoint."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import argparse
import json
import os
from pathlib import Path
import socket
import sys

from redis import Redis


SCHEDULER_HEARTBEAT_KEY = "mjobs:runtime:scheduler:last_success"
SCHEDULER_MIN_INTERVAL_SECONDS = 5
SCHEDULER_MAX_INTERVAL_SECONDS = 300
SCHEDULER_HEARTBEAT_GRACE_SECONDS = 30
HEALTH_REDIS_SOCKET_TIMEOUT_SECONDS = 1
REQUIRED_QUEUES = (
    "mjobs-ai", "mjobs-application", "mjobs-company-discovery",
    "mjobs-discovery", "mjobs-document",
)


def _worker_runtime_dependencies():
    """Load RQ dependencies only for worker health checks."""
    from rq import Queue, Worker
    from rq.defaults import DEFAULT_WORKER_TTL
    return Queue, Worker, DEFAULT_WORKER_TTL


def _worker_health_dependencies():
    """Load the RQ objects needed for bounded operator health summaries."""
    from rq import Queue, Worker
    from rq.defaults import DEFAULT_WORKER_TTL
    from rq.job import Job
    return Queue, Worker, Job, DEFAULT_WORKER_TTL


def _parse_timestamp(value: object) -> datetime | None:
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    try:
        if value.utcoffset() is None:
            return None
        return value.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None


def _is_fresh(value: object, *, now: datetime, max_age_seconds: int) -> bool:
    timestamp = _parse_timestamp(value)
    if timestamp is None:
        return False
    age = now - timestamp
    return timedelta(0) <= age <= timedelta(seconds=max_age_seconds)


def scheduler_heartbeat_ttl(interval_seconds: int) -> int:
    if (type(interval_seconds) is not int
            or not SCHEDULER_MIN_INTERVAL_SECONDS <= interval_seconds <= SCHEDULER_MAX_INTERVAL_SECONDS):
        raise ValueError("Scheduler interval must be from 5 through 300 seconds")
    return interval_seconds * 2 + SCHEDULER_HEARTBEAT_GRACE_SECONDS


def publish_scheduler_heartbeat(
    redis_connection, *, at: datetime | None = None, interval_seconds: int = 30,
) -> str:
    """Store a short-lived success timestamp after a complete scheduler tick."""
    ttl = scheduler_heartbeat_ttl(interval_seconds)
    timestamp = at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError("Scheduler heartbeat timestamp must be timezone-aware")
    value = json.dumps({
        "timestamp": timestamp.astimezone(timezone.utc).isoformat(),
        "interval_seconds": interval_seconds,
    }, separators=(",", ":"))
    redis_connection.set(
        SCHEDULER_HEARTBEAT_KEY,
        value,
        ex=ttl,
    )
    return value


def _scheduler_is_fresh(value: object, *, now: datetime) -> bool:
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(value, str):
        return False
    try:
        heartbeat = json.loads(value)
    except (TypeError, ValueError):
        return False
    if not isinstance(heartbeat, dict):
        return False
    interval = heartbeat.get("interval_seconds")
    try:
        max_age = scheduler_heartbeat_ttl(interval)
    except ValueError:
        return False
    return _is_fresh(heartbeat.get("timestamp"), now=now, max_age_seconds=max_age)


def scheduler_health_probe(redis_connection, *, now: datetime | None = None) -> bool:
    """Return whether a complete scheduler tick has a fresh success heartbeat."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        return False
    try:
        return _scheduler_is_fresh(
            redis_connection.get(SCHEDULER_HEARTBEAT_KEY),
            now=current.astimezone(timezone.utc),
        )
    except Exception:
        return False


def _worker_pid_exists_in_container(pid: object) -> bool:
    """Check Linux container-local process metadata without signaling it."""
    if sys.platform != "linux" or type(pid) is not int or pid <= 0:
        return False
    try:
        return Path(f"/proc/{pid}").is_dir()
    except OSError:
        return False


def worker_health_probe(
    redis_connection, queue: str, hostname: str, *, now: datetime | None = None,
) -> bool:
    """Require this container's active worker and heartbeat on the exact queue."""
    try:
        Queue, Worker, default_worker_ttl = _worker_runtime_dependencies()
    except Exception:
        return False
    if queue not in REQUIRED_QUEUES or not isinstance(hostname, str) or not hostname:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        return False
    current = current.astimezone(timezone.utc)
    try:
        queue_record = Queue(queue, connection=redis_connection)
        workers = Worker.all(connection=redis_connection, queue=queue_record)
    except Exception:
        return False

    for worker in workers:
        try:
            if getattr(worker, "hostname", None) != hostname:
                continue
            if not _worker_pid_exists_in_container(getattr(worker, "pid", None)):
                continue
            if queue not in worker.queue_names():
                continue
            if worker.get_state() not in ("idle", "busy"):
                continue
            worker_ttl = getattr(worker, "worker_ttl", default_worker_ttl)
            if type(worker_ttl) is not int or worker_ttl <= 0:
                continue
            if _is_fresh(
                getattr(worker, "last_heartbeat", None),
                now=current,
                max_age_seconds=worker_ttl + 60,
            ):
                return True
        except Exception:
            continue
    return False


def main(argv: list[str] | None = None) -> int:
    """Run a quiet, bounded Redis-only Docker health probe."""
    parser = argparse.ArgumentParser(prog="python -m services.runtime_health")
    parser.add_argument("role", choices=("worker", "scheduler"))
    arguments = parser.parse_args(argv)
    redis_url = os.environ.get("MJOBS_REDIS_URL")
    if not redis_url:
        return 1

    try:
        redis_connection = Redis.from_url(
            redis_url,
            socket_connect_timeout=HEALTH_REDIS_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=HEALTH_REDIS_SOCKET_TIMEOUT_SECONDS,
        )
    except Exception:
        return 1

    try:
        if arguments.role == "scheduler":
            ready = scheduler_health_probe(redis_connection)
        else:
            queue = os.environ.get("MJOBS_WORKER_QUEUE", "mjobs-application")
            ready = worker_health_probe(redis_connection, queue, socket.gethostname())
        return 0 if ready else 1
    except Exception:
        return 1
    finally:
        try:
            redis_connection.close()
        except Exception:
            pass


def read_runtime_health(redis_connection, *, now: datetime | None = None) -> dict:
    """Check a fresh scheduler tick and a live RQ consumer for every queue."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("Runtime health reference time must be timezone-aware")
    current = current.astimezone(timezone.utc)

    scheduler = False
    try:
        scheduler = _scheduler_is_fresh(redis_connection.get(SCHEDULER_HEARTBEAT_KEY), now=current)
    except Exception:
        pass

    _, Worker, default_worker_ttl = _worker_runtime_dependencies()
    workers = {queue: False for queue in REQUIRED_QUEUES}
    try:
        registered_workers = Worker.all(connection=redis_connection)
    except Exception:
        registered_workers = ()
    for worker in registered_workers:
        try:
            if worker.get_state() not in ("idle", "busy"):
                continue
            worker_ttl = getattr(worker, "worker_ttl", default_worker_ttl)
            if type(worker_ttl) is not int or worker_ttl <= 0:
                continue
            if not _is_fresh(getattr(worker, "last_heartbeat", None), now=current,
                             max_age_seconds=worker_ttl + 60):
                continue
            for queue in set(worker.queue_names()).intersection(workers):
                workers[queue] = True
        except Exception:
            continue
    return {"scheduler": scheduler, "workers": workers}


WORKER_HEALTH_DURATION_SAMPLE_SIZE = 100


def _registry_count(registry) -> int:
    count = registry.get_job_count(cleanup=False)
    if type(count) is not int or count < 0:
        raise ValueError("Invalid worker registry count")
    return count


def _completed_duration(job, *, now: datetime) -> float | None:
    started_at = _parse_timestamp(getattr(job, "started_at", None))
    ended_at = _parse_timestamp(getattr(job, "ended_at", None))
    if started_at is None or ended_at is None or ended_at < started_at or ended_at > now:
        return None
    return (ended_at - started_at).total_seconds()


def _read_registered_worker_health(redis_connection, Worker, default_worker_ttl):
    """Observe RQ worker hashes without Worker.all cleanup or construction.

    Worker.all removes expired registrations. Worker construction also raises the
    shared Redis socket timeout to its blocking-worker timeout. Neither belongs
    in the operator's bounded, read-only health request.
    """
    from rq.utils import decode_redis_hash

    prefix = Worker.redis_worker_namespace_prefix
    for key in Worker.all_keys(connection=redis_connection):
        if not isinstance(key, str) or not key.startswith(prefix) or key == prefix:
            raise ValueError("Invalid worker registry key")
        raw = redis_connection.hgetall(key)
        # A stale registry member can outlive its worker hash; keep it visible.
        data = decode_redis_hash(raw, decode_values=True) if raw else {}
        yield {
            "name": key[len(prefix):],
            "queues": data.get("queues", "").split(","),
            "state": data.get("state"),
            "last_heartbeat": data.get("last_heartbeat"),
            "worker_ttl": default_worker_ttl,
        }


def read_worker_health(redis_connection, *, now: datetime | None = None) -> dict:
    """Read bounded RQ worker and queue summaries without cleaning registries."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("Worker health reference time must be timezone-aware")
    current = current.astimezone(timezone.utc)
    Queue, Worker, Job, default_worker_ttl = _worker_health_dependencies()
    registered_workers = _read_registered_worker_health(redis_connection, Worker, default_worker_ttl)

    worker_rows = []
    workers_by_queue = {queue: [] for queue in REQUIRED_QUEUES}
    valid_states = {"started", "busy", "idle", "suspended"}
    for index, worker in enumerate(registered_workers, start=1):
        try:
            name = worker.get("name")
        except Exception:
            name = None
        if not isinstance(name, str) or not name.strip():
            name = f"worker-{index}"
        name = name[:120]

        metadata_valid = True
        try:
            queue_names = sorted(set(worker["queues"]).intersection(REQUIRED_QUEUES))
        except Exception:
            queue_names = []
            metadata_valid = False
        try:
            state = worker.get("state")
        except Exception:
            state = None
            metadata_valid = False
        if not isinstance(state, str) or state not in valid_states:
            state = "unknown"
            metadata_valid = False
        try:
            heartbeat = _parse_timestamp(worker.get("last_heartbeat"))
        except Exception:
            heartbeat = None
        try:
            worker_ttl = worker.get("worker_ttl", default_worker_ttl)
        except Exception:
            worker_ttl = None
        fresh = (
            metadata_valid
            and heartbeat is not None
            and type(worker_ttl) is int
            and worker_ttl > 0
            and _is_fresh(heartbeat, now=current, max_age_seconds=worker_ttl + 60)
        )
        row = {
            "name": name,
            "queues": queue_names,
            "state": state,
            "heartbeat": heartbeat.isoformat() if heartbeat is not None else None,
            "stale": not fresh,
        }
        worker_rows.append(row)
        for queue_name in queue_names:
            workers_by_queue[queue_name].append(row)

    queue_rows = []
    for queue_name in REQUIRED_QUEUES:
        queue = Queue(queue_name, connection=redis_connection)
        finished_registry = queue.finished_job_registry
        finished_ids = finished_registry.get_job_ids(
            start=0,
            end=WORKER_HEALTH_DURATION_SAMPLE_SIZE - 1,
            desc=True,
            cleanup=False,
        )
        if len(finished_ids) > WORKER_HEALTH_DURATION_SAMPLE_SIZE:
            finished_ids = finished_ids[:WORKER_HEALTH_DURATION_SAMPLE_SIZE]
        completed_jobs = Job.fetch_many(finished_ids, connection=redis_connection) if finished_ids else []
        durations = [duration for job in completed_jobs if job is not None
                     if (duration := _completed_duration(job, now=current)) is not None]
        queue_workers = workers_by_queue[queue_name]
        heartbeats = [parsed for row in queue_workers
                      if (parsed := _parse_timestamp(row["heartbeat"])) is not None]
        active_workers = sum(
            not row["stale"] and row["state"] in {"started", "busy", "idle"}
            for row in queue_workers
        )
        queue_depth = queue.count
        if type(queue_depth) is not int or queue_depth < 0:
            raise ValueError("Invalid worker queue depth")
        queue_rows.append({
            "name": queue_name,
            "worker_heartbeat": max(heartbeats).isoformat() if heartbeats else None,
            "active_workers": active_workers,
            "stale_workers": sum(row["stale"] for row in queue_workers),
            "running_tasks": _registry_count(queue.started_job_registry),
            "queue_depth": queue_depth,
            "failed_tasks": _registry_count(queue.failed_job_registry),
            "average_duration_seconds": round(sum(durations) / len(durations), 3) if durations else None,
        })

    return {
        "observed_at": current.isoformat(),
        "workers": sorted(worker_rows, key=lambda row: row["name"]),
        "queues": queue_rows,
    }


if __name__ == "__main__":
    raise SystemExit(main())
