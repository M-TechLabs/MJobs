"""Single application worker; outbox dispatcher restores queue connectivity."""
import importlib
import os
import logging
import re
import threading

from redis import Redis
from redis.exceptions import RedisError
from rq import Worker

from packages.persistence.store import Store
from packages.domain.operation_mode import operation_mode_from_env
from workers.dispatch import DISPATCH_DATABASE_LOCK, dispatch_pending
from workers.operations import CATEGORIES, QUEUES, category_limit, timeout
from workers.structured_logging import configure_operation_logger
from services.applications.provider_registry import configured_application_registry
from services.applications.configuration import configured_submission_policy
from services.discovery.sources.registry import (
    configured_extension_registry_module,
    configured_source_registry,
)


_WORKER_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

# Modules the outbox dispatcher thread lazily imports on its sweeps after Redis
# becomes reachable, including recovery of expired operations. RQ forks its work
# horse from the main thread, so a module import lock held by the dispatcher
# thread at fork time stays locked in the child (the owning thread does not
# exist there). Preload every one of them on the main thread before the
# dispatcher thread or RQ worker starts: workers.browser_quiet_hours and
# services.matching.preparation_priority (dispatch._pending_operations/claim),
# services.company_discovery.monitoring and fixture_monitoring
# (operations.recover_expired and company_refresh_saved),
# services.applications.run_requests plus its supporting_documents/archive_store
# helpers and state_machine (APPLY_MOCK recovery), services.ai.durable_evaluation
# and workers.retries (AI_EVALUATE_QUEUED recovery), and
# workers.application_form_review (APPLICATION_FORM_REVIEW recovery).
_DISPATCHER_LAZY_IMPORTS = (
    "workers.browser_quiet_hours",
    "services.matching.preparation_priority",
    "services.company_discovery.monitoring",
    "services.company_discovery.fixture_monitoring",
    "services.applications.run_requests",
    "services.applications.supporting_documents",
    "services.applications.state_machine",
    "services.documents.archive_store",
    "services.ai.durable_evaluation",
    "workers.retries",
    "workers.application_form_review",
)


def _worker_log_level():
    """Return a validated RQ console log level without changing audit logging."""
    configured = os.environ.get("MJOBS_WORKER_LOG_LEVEL", "WARNING")
    level = configured.strip().upper()
    if level not in _WORKER_LOG_LEVELS:
        raise ValueError("Unsupported worker log level")
    return level


class _RQLogSanitizer(logging.Filter):
    """Strip sensitive payloads from RQ worker log records at every level."""

    _LOGGERS = (
        "rq.worker", "rq.job", "rq.registry", "rq.queue", "rq.webhook", "rq.scripts",
    )
    _REGISTRY_CLEANUP = re.compile(
        r"Moved to FailedJobRegistry, due to "
        r"(?P<error>[A-Za-z_][A-Za-z0-9_.]{0,127}), at .+",
    )
    _SECRET_SHAPED_ERROR = re.compile(
        r"(?:^|[._:-])(?:api[_-]?key|access[_-]?(?:key|token)|secret|token|"
        r"password|credential)(?:$|[._:-])",
        re.IGNORECASE,
    )
    _REDACTED_PATTERNS = (
        ("result: %r", "Worker %s: result: <redacted>", (0,)),
        ("received message: %s", "Worker %s: received message: <redacted>", (0,)),
        ("exception raised while executing (%s)",
         "Worker %s: job %s: exception raised while executing (%s) <redacted>", (0, 1, 2)),
        ("failed (%s)", "Worker %s: job %s failed (<redacted>)", (0, 1)),
        ("could not connect to Redis instance: %s",
         "Worker %s: could not connect to Redis instance: <redacted> retrying...", (0,)),
        ("pubsub thread exiting on %s",
         "Worker %s: pubsub thread exiting on <redacted>", (0,)),
        ("handling failure: %s", "Job %s: handling failure: <redacted>", (0,)),
        ("sending %s webhook to %s", "Job %s: sending %s webhook to <redacted>", (0, 1)),
        ("Failed to send webhook to %s for job %s",
         "Failed to send webhook to <redacted> for job %s", (1,)),
        ("%s cleanup: %s %s", "%s cleanup: %s <redacted>", (0, 1)),
    )

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.msg
        if isinstance(message, str):
            args = record.args if isinstance(record.args, tuple) else ()
            for marker, template, keep in self._REDACTED_PATTERNS:
                if marker in message:
                    if marker == "%s cleanup: %s %s" and len(args) >= 3:
                        cleanup = args[2]
                        match = (self._REGISTRY_CLEANUP.fullmatch(cleanup)
                                 if isinstance(cleanup, str) else None)
                        if (match is not None
                                and not self._SECRET_SHAPED_ERROR.search(
                                    match.group("error"))):
                            # Keep bounded registry/job/error-class evidence
                            # without the arbitrary exception string or timestamp.
                            record.msg = (
                                "%s cleanup: %s Moved to FailedJobRegistry, "
                                "due to %s"
                            )
                            record.args = (
                                args[0], args[1], match.group("error"),
                            )
                            break
                    if all(index < len(args) for index in keep):
                        record.msg = template
                        record.args = tuple(args[index] for index in keep)
                    else:
                        record.msg = "Worker: <redacted>"
                        record.args = ()
                    break
        # RQ attaches raw job arguments/kwargs as LogRecord extras on exception
        # logs, and cached formatting can retain traceback text. Drop all of it.
        record.exc_text = None
        for attribute in ("arguments", "kwargs"):
            if hasattr(record, attribute):
                delattr(record, attribute)
        # Never allow raw exception tracebacks/values through RQ error logs.
        if record.exc_info:
            exc_type = record.exc_info[0]
            type_name = exc_type.__name__ if isinstance(exc_type, type) else "Exception"
            record.exc_info = None
            if isinstance(record.msg, str):
                record.msg = f"{record.msg} (exception={type_name})"
        return True


def _install_rq_log_sanitizer(worker=None):
    """Attach the idempotent sanitizer to RQ loggers and the worker logger."""
    loggers = [logging.getLogger(name) for name in _RQLogSanitizer._LOGGERS]
    worker_logger = getattr(worker, "log", None)
    if isinstance(worker_logger, logging.Logger) and worker_logger not in loggers:
        loggers.append(worker_logger)
    for logger in loggers:
        if not any(isinstance(existing, _RQLogSanitizer) for existing in logger.filters):
            logger.addFilter(_RQLogSanitizer())


def main():
    configured_submission_policy()
    from services.applications.browser_profiles import configured_browser_profile
    configured_browser_profile()
    log_level = _worker_log_level()
    operation_mode = operation_mode_from_env()
    store = Store(os.environ["MJOBS_DATABASE_URL"])
    try:
        _run_with_store(store, operation_mode, log_level)
    finally:
        store.engine.dispose()


def _run_with_store(store, operation_mode, log_level):
    """Run startup and dispatch while the caller owns Store cleanup."""
    store.bind_workspace_mode(operation_mode)
    redis_url = os.environ["MJOBS_REDIS_URL"]
    queue = os.environ.get("MJOBS_WORKER_QUEUE", "mjobs-application")
    if queue not in QUEUES.values():
        raise ValueError("Unsupported worker queue")
    timeout()
    for category in CATEGORIES:
        category_limit(category)
    registry_module = configured_extension_registry_module()
    configured_source_registry(registry_module)
    configured_application_registry(registry_module)
    # RQ forks its work horse while the outbox thread can import scoring code.
    # Load the task graph and every dispatcher-lazy module on this thread first:
    # a forked child cannot release a module lock inherited from the now-absent
    # dispatcher thread (for example httpx during a cold restart, or
    # workers.browser_quiet_hours when a freshly restarted Redis lets a pending
    # operation be enqueued while the RQ worker is forking). Importing here
    # performs no task/provider work.
    from workers.tasks import execute_operation  # noqa: F401
    _preload_dispatcher_imports()

    stopped = threading.Event()

    def dispatch():
        while not stopped.is_set():
            try:
                dispatch_pending(store, redis_url, registry_module=registry_module)
            except Exception as error:
                logging.warning("Outbox dispatch will retry: %s", type(error).__name__)
            stopped.wait(2)

    # The first recovery sweep can finish before RQ startup continues. Its
    # committed terminal event needs the INFO sink installed before it runs.
    configure_operation_logger()
    thread = threading.Thread(target=dispatch, daemon=True)
    redis = None
    thread_started = False
    try:
        thread.start()
        thread_started = True
        redis = Redis.from_url(redis_url, socket_connect_timeout=5, socket_timeout=10)
        worker = Worker([queue], connection=redis, log_job_description=False)
        _install_rq_log_sanitizer(worker)
        _serialize_work_horse_fork(worker, DISPATCH_DATABASE_LOCK)
        worker.work(logging_level=log_level)
    finally:
        try:
            stopped.set()
            if thread_started:
                thread.join(timeout=5)
        finally:
            try:
                if redis is not None:
                    redis.close()
            except RedisError:
                # A disconnected cleanup must not replace the worker's outcome.
                logging.warning("Worker Redis connection cleanup failed")


def _preload_dispatcher_imports():
    """Load modules the outbox thread could lazily import before any fork."""
    for module_name in _DISPATCHER_LAZY_IMPORTS:
        importlib.import_module(module_name)


def _serialize_work_horse_fork(worker, database_lock):
    """Fork RQ work horses only outside an active dispatcher transaction."""
    fork_work_horse = getattr(worker, "fork_work_horse", None)
    if not callable(fork_work_horse):
        return False

    def serialized_fork(job, queue):
        with database_lock:
            return fork_work_horse(job, queue)

    worker.fork_work_horse = serialized_fork
    return True


if __name__ == "__main__":
    main()
