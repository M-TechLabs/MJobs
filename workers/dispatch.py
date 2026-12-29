"""Durable database outbox with bounded Redis/RQ dispatch."""
import threading

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue
from rq.job import Job
from rq.exceptions import NoSuchJobError
from sqlalchemy import case, or_, select, text

from packages.domain.operation_types import validate_operation_type
from packages.persistence import models as m
from packages.persistence.store import identity, now, upsert
from services.audit_history import record_application_preparation_event
from services.automation.queue_pause import (
    filter_paused_queue_rows, INTERNAL_RESUME_CHECKPOINTS,
)
from workers.operations import (
    QUEUES,
    fence_saved_search_admission,
    is_inert_lever_operation,
    recover_expired,
    terminalize_invalid_operation_type,
    timeout,
)

# The worker parent starts this outbox dispatcher in a sibling thread and later
# forks RQ work horses. A child inherits the parent's open SQLite connection and
# lock state; forking during an active dispatcher transaction can make the
# child's own durable reads and writes fail with "database is locked". Hold this
# lock for every dispatcher database transaction and around each work-horse
# fork so a child never inherits an active transaction.
DISPATCH_DATABASE_LOCK = threading.Lock()


def enqueue_operation(store, kind, entity_id, params, *, connection=None, preparation_priority=None,
                      task_key=None, reuse_saved_tailor_resume=False):
    validate_operation_type(kind)
    if kind not in QUEUES:
        raise ValueError("Unsupported operation kind")
    if task_key is not None and (not isinstance(task_key, str) or not task_key or len(task_key) > 256):
        raise ValueError("Invalid task key")
    operation_id = (identity("operation-task", kind, task_key)
                    if task_key is not None else identity(kind, entity_id, params))
    saved_params = {**params, "preparation_priority": preparation_priority} if preparation_priority else params
    values = {"id": operation_id, "kind": kind, "entity_id": entity_id,
        "params": saved_params, "state": "QUEUED", "error": None, "updated_at": now()}
    def persist(conn):
        fence_saved_search_admission(conn, kind, entity_id, params)
        # A manual campaign request remains the same request after profile or
        # campaign edits. Preserve its original snapshot on retries instead of
        # turning a network retry into a second discovery operation.
        snapshot = params.get("campaign_snapshot")
        if (kind == "DISCOVER" and isinstance(params.get("request_id"), str)
                and params["request_id"] and isinstance(params.get("source_id"), str)
                and isinstance(params.get("search_profile_id"), str) and isinstance(snapshot, dict)
                and isinstance(snapshot.get("criteria"), dict)
                and "campaign_configuration" in snapshot["criteria"]):
            if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == entity_id).with_for_update()).scalar_one()
            prior = conn.execute(select(m.operations.c.id).where(
                m.operations.c.kind == kind,
                m.operations.c.entity_id == entity_id,
                m.operations.c.params["request_id"].as_string() == params["request_id"],
                m.operations.c.params["source_id"].as_string() == params["source_id"],
                m.operations.c.params["search_profile_id"].as_string() == params["search_profile_id"],
                m.operations.c.params["campaign_snapshot"]["criteria"][
                    "campaign_configuration"]["configuration_version"].as_string().is_not(None),
            ).limit(1)).scalar_one_or_none()
            if prior is not None:
                return prior
        if kind == "PREPARE" and preparation_priority:
            # Serialize request identity per profile, including across API processes.
            if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            profile_version = conn.execute(select(m.profiles.c.version).where(
                m.profiles.c.id == entity_id).with_for_update()).scalar_one()
            if params.get("request_id"):
                prior = conn.execute(select(m.operations).where(
                    m.operations.c.kind == kind, m.operations.c.entity_id == entity_id,
                    m.operations.c.params["request_id"].as_string() == params["request_id"],
                )).mappings().first()
                if prior:
                    original = {k: v for k, v in prior["params"].items()
                                if k not in {"preparation_priority",
                                             "pipeline_workbench_action_fingerprint"}
                                and k not in INTERNAL_RESUME_CHECKPOINTS}
                    requested = dict(params)
                    if reuse_saved_tailor_resume and "tailor_resume" in original:
                        requested["tailor_resume"] = original["tailor_resume"]
                    if original != requested:
                        raise ValueError("PREPARATION_REQUEST_CONFLICT")
                    return prior["id"]
            if conn.execute(select(m.operations.c.id).where(
                m.operations.c.kind == "DISCOVER", m.operations.c.entity_id == entity_id,
                m.operations.c.state.in_(["QUEUED", "RUNNING"]),
                m.operations.c.params["rescore_only"].as_boolean() == True,
            ).limit(1)).scalar_one_or_none():
                raise ValueError("PROFILE_SCORING_IN_PROGRESS")
            if profile_version != preparation_priority["profile_version"]:
                raise ValueError("PREPARATION_INPUT_CHANGED")
            from services.documents.tailor import target_fingerprint
            job = conn.execute(select(m.jobs).where(
                m.jobs.c.id == params["job_id"]).with_for_update()).mappings().one()
            if target_fingerprint(job) != preparation_priority["job_fingerprint"]:
                raise ValueError("PREPARATION_INPUT_CHANGED")
        upsert(conn, m.operations, values)
        if task_key is not None:
            persisted = conn.execute(select(m.operations.c.kind, m.operations.c.entity_id).where(
                m.operations.c.id == operation_id)).mappings().one()
            if persisted["kind"] != kind or persisted["entity_id"] != entity_id:
                raise ValueError("TASK_IDENTITY_CONFLICT")
        _record_queued_preparation(conn, kind, entity_id, params, operation_id)
        return operation_id
    if connection is None:
        with store.engine.begin() as owned_connection:
            return persist(owned_connection)
    else:
        return persist(connection)


def _record_queued_preparation(connection, kind, profile_id, params, operation_id):
    if kind == "PREPARE" and isinstance(params.get("job_id"), str):
        record_application_preparation_event(
            connection, "APPLICATION_QUEUED", profile_id,
            params["job_id"], operation_id)


def _pending_operations(connection):
    """Select durable outbox work with explicit high-priority discovery first."""
    priority = case(
        (m.operations.c.params["dispatch_priority"].as_string() == "HIGH", 0),
        else_=1,
    )
    statement = select(m.operations).where(
        m.operations.c.state == "QUEUED",
        or_(m.operations.c.next_attempt_at.is_(None), m.operations.c.next_attempt_at <= now()),
    )
    from workers.browser_quiet_hours import (
        application_browser_clause,
        browser_diagnostic_clause,
        document_worker_clause,
        high_cpu_clause,
        is_application_browser_quiet,
        is_document_quiet,
        is_high_cpu_quiet,
        is_quiet,
        scheduled_browser_discovery_clause,
    )
    if is_quiet():
        # Leave scheduled BrowserCollection work and its diagnostic reruns
        # durable and unclaimed until the first post-window pass.
        statement = statement.where(~or_(
            scheduled_browser_discovery_clause(),
            browser_diagnostic_clause(),
        ))
    if is_document_quiet():
        statement = statement.where(~document_worker_clause())
    if is_application_browser_quiet():
        statement = statement.where(~application_browser_clause())
    if is_high_cpu_quiet():
        statement = statement.where(~high_cpu_clause())
    rows = list(connection.execute(
        statement.order_by(priority, m.operations.c.updated_at, m.operations.c.id),
    ).mappings())
    rows = [row for row in rows if not is_inert_lever_operation(connection, row)]
    rows = filter_paused_queue_rows(connection, rows)
    from services.matching.preparation_priority import scheduling_key
    timestamp = now()
    preparations = iter(sorted((row for row in rows if row["kind"] == "PREPARE"),
                               key=lambda row: scheduling_key(row, timestamp)))
    return [next(preparations) if row["kind"] == "PREPARE" else row for row in rows]


def dispatch_pending(store, redis_url, *, registry_module=None):
    with DISPATCH_DATABASE_LOCK:
        recover_expired(store)
    redis = None
    try:
        redis = Redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
        redis.ping()
        # One dispatcher owns the outbox at a time, including the Redis enqueue.
        with DISPATCH_DATABASE_LOCK:
            with store.engine.begin() as connection:
                if connection.dialect.name == "postgresql":
                    if not connection.execute(text("SELECT pg_try_advisory_xact_lock(649106602)")).scalar_one():
                        return {"status": "DISPATCHER_ACTIVE", "count": 0}
                elif connection.dialect.name == "sqlite":
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                rows = _pending_operations(connection)
                count = 0
                for row in rows:
                    if terminalize_invalid_operation_type(store, connection, row, QUEUES):
                        continue
                    try:
                        job = Job.fetch(row["id"], connection=redis)
                        if job.get_status() in ("queued", "started", "scheduled", "deferred"):
                            continue
                        job.delete()
                    except NoSuchJobError:
                        pass
                    task_options = ({"registry_module": registry_module}
                                    if registry_module is not None else {})
                    Queue(QUEUES[row["kind"]], connection=redis).enqueue(
                        "workers.tasks.execute_operation", row["id"], **task_options,
                        job_id=row["id"], job_timeout=timeout(),
                        result_ttl=86400, failure_ttl=86400)
                    count += 1
        return {"status": "DISPATCHED", "count": count}
    except RedisError:
        return {"status": "QUEUE_UNAVAILABLE", "count": 0}
    finally:
        if redis is not None:
            try:
                redis.close()
            except RedisError:
                # Cleanup cannot revoke an acknowledged queue delivery. The
                # durable operation and RQ job identity fence any reconnect.
                pass
